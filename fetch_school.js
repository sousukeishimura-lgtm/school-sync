'use strict';

const crypto = require('node:crypto');
const fs = require('node:fs');
const http = require('node:http');
const https = require('node:https');
const net = require('node:net');
const path = require('node:path');
const tls = require('node:tls');
const zlib = require('node:zlib');
require('dotenv').config({ path: path.join(__dirname, '.env') });
const { chromium } = require('playwright');

// ============================================================
// 定数設定（URL・セレクタが変わった場合はここを書き換える）
// ============================================================
const URLS = {
  CLASSI_HOME: 'https://platform.classi.jp/',
  CLASSI_SECTIONS: [
    ['notification', 'https://platform.classi.jp/notification', 1800, 3500],
    ['calendar_todo', 'https://platform.classi.jp/calendar/#/todo', 2000, 2000],
    ['message', 'https://platform.classi.jp/message', 1800, 1500],
    ['questionnaire', 'https://platform.classi.jp/questionnaire#/', 1800, 1500],
    ['webtest', 'https://platform.classi.jp/webtest/#/exam', 1800, 1500],
    ['training', 'https://training.classi.jp/student/', 2200, 2000],
    ['mokuroku', 'https://mokuroku.classi.jp/', 2200, 2000],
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
      'input[name="school_code"], input[name*="school" i], input[id*="school" i], input[placeholder*="学校" i]',
    USER_ID_INPUT:
      'input[name="user"], input[name*="user" i], input[name*="login" i], input[autocomplete="username"], input[placeholder*="ユーザー" i]',
    USER_ID_FALLBACK_INPUT:
      'input[type="text"]:not([name*="school" i]):not([id*="school" i]):not([placeholder*="学校" i]), input[type="email"]',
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
const OCR_CACHE_FILE = path.join(DATA_DIR, 'ocr_cache.json');
const OCR_LANG_CACHE_DIR = path.join(DATA_DIR, 'ocr_lang_cache');
const OCR_LANG_PATH = path.join(
  BASE_DIR,
  'node_modules',
  '@tesseract.js-data',
  'jpn',
  '4.0.0_best_int'
);
const OCR_ENABLED = process.env.LOILO_OCR_ENABLED !== 'false';
function envIntClamped(raw, fallback, min, max) {
  const n = Number(raw);
  if (raw === undefined || raw === '' || !Number.isFinite(n)) return fallback;
  return Math.min(max, Math.max(min, Math.floor(n)));
}
const OCR_MAX_IMAGES_PER_RUN = envIntClamped(process.env.LOILO_OCR_MAX_IMAGES, 15, 0, 100);
const OCR_MAX_IMAGE_BYTES = envIntClamped(
  process.env.LOILO_OCR_MAX_BYTES, 3 * 1024 * 1024, 1024, 10 * 1024 * 1024
);
const OCR_MAX_TOTAL_BYTES = Math.max(
  OCR_MAX_IMAGE_BYTES,
  envIntClamped(process.env.LOILO_OCR_MAX_TOTAL_BYTES, 20 * 1024 * 1024, 1024, 100 * 1024 * 1024)
);
const OCR_MAX_TEXT_CHARS = 800;
const OCR_CACHE_MAX_ENTRIES = 500;
const OCR_CACHE_MAX_AGE_DAYS = 30;
const OCR_CACHE_SCHEMA_VERSION = 2;

const ARGS = new Set(process.argv.slice(2));
const SMOKE_ONLY = ARGS.has('--smoke');
const LOGIN_LOILO_ONLY = ARGS.has('--login-loilo');
const HEADLESS = LOGIN_LOILO_ONLY ? false : process.env.HEADLESS !== 'false';

// ============================================================
// 時刻・テキスト整形ユーティリティ（テスト対象）
// ============================================================
function sleep(ms) {
  if (process.env.SCHOOL_SYNC_FAST_SLEEP === '1' || ms <= 0) {
    return new Promise((resolve) => setImmediate(resolve));
  }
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
  const footerIdx = txt.lastIndexOf('ヘルプページ');
  if (footerIdx > 0) txt = txt.slice(0, footerIdx);
  const copyrightIdx = txt.lastIndexOf('© Benesse');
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
    if (idx >= 0 && idx + m.length > bestStart) bestStart = idx + m.length;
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

function loadSyncWindowPastDays(configPath = path.join(BASE_DIR, 'config.json')) {
  try {
    if (!fs.existsSync(configPath)) return 14;
    const parsed = JSON.parse(fs.readFileSync(configPath, 'utf8'));
    const raw = parsed && typeof parsed === 'object' ? parsed.sync_window_past_days : undefined;
    const n = Number(raw);
    if (raw === undefined || raw === '' || typeof raw === 'boolean' || !Number.isFinite(n)) {
      return 14;
    }
    return Math.min(365, Math.max(0, Math.floor(n)));
  } catch {
    return 14;
  }
}

function isLoiLoDeadlineLine(line) {
  return (
    /^(?:今日|明日|明後日)(?:\s+\d{1,2}:\d{2}|\s*締切|$)/.test(line) ||
    /^(?:\d{4}年)?\d{1,2}月\d{1,2}日(?:[(（][^）)]*[)）])?(?:\s+\d{1,2}:\d{2}|\s*締切|$)/.test(line) ||
    /^\d{1,2}:\d{2}(?:\s*締切)?$/.test(line)
  );
}

const LOILO_CLOSED_DATE_HEADER_RE =
  /^(\d{4})年(\d{1,2})月(\d{1,2})日(?:[(（][^）)]*[)）])?(?:\s*締切)?$/;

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
    if (LOILO_CLOSED_DATE_HEADER_RE.test(line)) break;
    activeLines.push(line);
  }
  const boxes = [];
  for (let i = 0; i < activeLines.length; i++) {
    const cur = activeLines[i];
    const next = activeLines[i + 1] || '';
    if (isLoiLoDeadlineLine(next)) {
      boxes.push({ title: cur, deadline_text: next });
      i += 1;
    } else {
      boxes.push({ title: cur, deadline_text: '' });
    }
  }
  return boxes;
}

function parseLoiLoRecentSubmissionBoxes(
  subText,
  { nowDate = new Date(), pastDays = 14, maxClosedBoxes = 15 } = {}
) {
  if (!subText) return [];
  const active = parseLoiLoActiveBoxes(subText).map((b) => ({
    title: b.title,
    deadline_text: b.deadline_text,
    is_closed: false,
  }));
  const limitPastDays = Math.min(365, Math.max(0, Number.isFinite(Number(pastDays)) ? Math.floor(Number(pastDays)) : 14));
  if (limitPastDays <= 0) return active;

  const lines = subText
    .split('\n')
    .map((l) => l.trim())
    .filter(Boolean);

  const jstNow = new Date(nowDate.getTime() + 9 * 60 * 60 * 1000);
  const todayUtcMs = Date.UTC(jstNow.getUTCFullYear(), jstNow.getUTCMonth(), jstNow.getUTCDate());
  const headerRe = LOILO_CLOSED_DATE_HEADER_RE;
  const seenTitles = new Set(active.map((b) => b.title));
  const closed = [];

  let inClosedRange = false;
  let curHeaderDateText = '';
  let curHeaderYmd = '';

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const hm = line.match(headerRe);
    if (hm) {
      const y = Number(hm[1]);
      const m = Number(hm[2]);
      const d = Number(hm[3]);
      const candUtcMs = Date.UTC(y, m - 1, d);
      const candCheck = new Date(candUtcMs);
      const validDate =
        candCheck.getUTCFullYear() === y &&
        candCheck.getUTCMonth() === m - 1 &&
        candCheck.getUTCDate() === d;
      const diffDays = validDate ? (todayUtcMs - candUtcMs) / 86400000 : -1;
      if (validDate && diffDays >= 0 && diffDays <= limitPastDays) {
        inClosedRange = true;
        curHeaderDateText = line;
        curHeaderYmd = `${y}年${m}月${d}日`;
      } else {
        inClosedRange = false;
        curHeaderDateText = '';
        curHeaderYmd = '';
      }
      continue;
    }

    if (!inClosedRange) continue;
    if (line === '募集中' || line === '提出箱' || line === '締切なし' || line.includes('募集中の提出箱はありません')) {
      continue;
    }
    if (isLoiLoDeadlineLine(line)) continue;

    const next = lines[i + 1] || '';
    let deadlineText = curHeaderDateText;
    if (next && !headerRe.test(next) && isLoiLoDeadlineLine(next)) {
      if (/^\d{1,2}:\d{2}(?:\s*締切)?$/.test(next)) {
        deadlineText = `${curHeaderYmd} ${next}`;
      } else if (/^\d{1,2}月\d{1,2}日/.test(next)) {
        const yMatch = curHeaderYmd.match(/^(\d{4})年/);
        deadlineText = yMatch ? `${yMatch[1]}年${next}` : next;
      } else {
        deadlineText = next;
      }
      i += 1;
    }

    if (!seenTitles.has(line) && closed.length < maxClosedBoxes) {
      seenTitles.add(line);
      closed.push({
        title: line,
        deadline_text: deadlineText,
        is_closed: true,
      });
    }
  }

  return [...active, ...closed];
}

const LOILO_SUBMITTED_DETAIL_RE =
  /(?:\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?|\d{1,2}月\d{1,2}日|\d{1,2}\/\d{1,2}|\d{1,2}:\d{2}|提出済|提出完了|再提出|提出を取り消す)/;
const LOILO_DEADLINE_NOISE_RE = /締切/;
const LOILO_STRONG_SELF_SUBMITTED_LINE_RE = /^(?:提出を取り消す|提出取り消し|再提出(?:する)?)$/;
const LOILO_STATUS_SUBMITTED_LINE_RE = /^(?:提出済(?:み)?|提出完了)$/;
const LOILO_UNSUBMITTED_LINE_RE = /^未提出(?:\b|\s|[(（]|$)/;

function detectLoiLoBoxSubmitted(
  detailMain,
  studentName,
  { isClosed = false, badge = '', detailLoaded = true } = {}
) {
  const hasSubmittedBadge =
    !isClosed && /提出済/.test(String(badge || '')) && !/募集中/.test(String(badge || ''));

  if (!detailLoaded || !detailMain) {
    return hasSubmittedBadge;
  }

  const lines = String(detailMain)
    .split('\n')
    .map((l) => l.trim())
    .filter(Boolean);
  if (lines.length === 0) {
    return hasSubmittedBadge;
  }

  const hasUnsubmittedLine = lines.some((l) => LOILO_UNSUBMITTED_LINE_RE.test(l));
  if (hasSubmittedBadge && !hasUnsubmittedLine) {
    return true;
  }

  const isSubmittedEvidence = (text) =>
    !LOILO_DEADLINE_NOISE_RE.test(text) && LOILO_SUBMITTED_DETAIL_RE.test(text);

  const normStudent = String(studentName || '').replace(/[\s\u3000]+/g, '');
  if (normStudent.length >= 2) {
    for (let i = 0; i < lines.length; i++) {
      const normLine = lines[i].replace(/[\s\u3000]+/g, '');
      if (!normLine.includes(normStudent)) continue;
      const sameLineRest = normLine.replace(normStudent, '');
      if (isSubmittedEvidence(sameLineRest)) {
        return true;
      }
      const maxCheck = Math.min(lines.length - 1, i + 3);
      for (let j = i + 1; j <= maxCheck; j++) {
        if (LOILO_UNSUBMITTED_LINE_RE.test(lines[j])) break;
        if (isSubmittedEvidence(lines[j])) {
          return true;
        }
      }
    }
  }

  if (lines.some((l) => LOILO_STRONG_SELF_SUBMITTED_LINE_RE.test(l))) {
    return true;
  }
  if (
    !hasUnsubmittedLine &&
    lines.some((l) => LOILO_STATUS_SUBMITTED_LINE_RE.test(l))
  ) {
    return true;
  }
  return false;
}

function isValidUtcYmd(y, month, day) {
  if (!Number.isInteger(y) || month < 1 || month > 12 || day < 1 || day > 31) return false;
  const d = new Date(Date.UTC(y, month - 1, day));
  return d.getUTCFullYear() === y && d.getUTCMonth() === month - 1 && d.getUTCDate() === day;
}

function isRecentTimelineEntry(dateLine, nowDate = new Date(), lookbackDays = 10) {
  const m = String(dateLine || '').match(/(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日/);
  if (!m) return false;
  const explicitYear = m[1] !== undefined ? Number(m[1]) : null;
  const month = Number(m[2]);
  const day = Number(m[3]);
  const jstNow = new Date(nowDate.getTime() + 9 * 60 * 60 * 1000);
  const year = jstNow.getUTCFullYear();
  const years = explicitYear !== null ? [explicitYear] : [year, year - 1, year + 1];
  const todayUtc = Date.UTC(jstNow.getUTCFullYear(), jstNow.getUTCMonth(), jstNow.getUTCDate());
  for (const y of years) {
    if (!isValidUtcYmd(y, month, day)) continue;
    const cand = Date.UTC(y, month - 1, day);
    const diffDays = (todayUtc - cand) / 86400000;
    if (diffDays >= -1 && diffDays <= lookbackDays) return true;
  }
  return false;
}

function parseTimelineDateMs(dateLine, nowDate = new Date()) {
  const m = String(dateLine || '').match(
    /(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日(?:[(（][^）)]*[)）])?(?:\s*(\d{1,2}):(\d{2}))?/
  );
  if (!m) return 0;
  const explicitYear = m[1] !== undefined ? Number(m[1]) : null;
  const month = Number(m[2]);
  const day = Number(m[3]);
  const hour = m[4] !== undefined ? Number(m[4]) : 0;
  const minute = m[5] !== undefined ? Number(m[5]) : 0;
  if (hour < 0 || hour > 23 || minute < 0 || minute > 59) return 0;
  const jstNow = new Date(nowDate.getTime() + 9 * 60 * 60 * 1000);
  const year = jstNow.getUTCFullYear();
  const years = explicitYear !== null ? [explicitYear] : [year, year - 1, year + 1];
  let bestMs = 0;
  let bestAbsDiff = Infinity;
  for (const y of years) {
    if (!isValidUtcYmd(y, month, day)) continue;
    const candMs = Date.UTC(y, month - 1, day, hour, minute) - 9 * 60 * 60 * 1000;
    const absDiff = Math.abs(nowDate.getTime() - candMs);
    if (absDiff < bestAbsDiff) {
      bestAbsDiff = absDiff;
      bestMs = candMs;
    }
  }
  return bestMs;
}

function sortOcrCandidatesNewestFirst(candidates) {
  return [...(candidates || [])].sort((a, b) => {
    const diff = (Number(b && b.timestampMs) || 0) - (Number(a && a.timestampMs) || 0);
    if (diff !== 0) return diff;
    return (Number(a && a.orderIndex) || 0) - (Number(b && b.orderIndex) || 0);
  });
}

function maskOcrPii(text) {
  if (!text) return '';
  return String(text)
    .replace(/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/g, '[EMAIL]')
    .replace(/\+81[\s‐‑‒–—−-]?\d{1,4}[\s‐‑‒–—−-]?\d{1,4}[\s‐‑‒–—−-]?\d{3,4}/g, '[TEL]')
    .replace(/(?<![0-9])0\d{1,4}[‐‑‒–—−-]\d{1,4}[‐‑‒–—−-]\d{3,4}(?![0-9])/g, '[TEL]')
    .replace(/(?<![0-9])0[5789]0\d{8}(?![0-9])/g, '[TEL]')
    .replace(/(?<![0-9])0\d{1,4}[ \u3000]\d{1,4}[ \u3000]\d{3,4}(?![0-9])/g, '[TEL]');
}

function escapeOcrBoundaryTags(text) {
  if (!text) return '';
  return String(text)
    .replace(/<\s*(\/?)\s*ocr_text(?:[\s/][^>]*)?>/gi, (_m, slash) =>
      slash ? '&lt;/ocr_text&gt;' : '&lt;ocr_text&gt;'
    )
    .replace(/<\s*(\/?)\s*card_text(?:[\s/][^>]*)?>/gi, (_m, slash) =>
      slash ? '&lt;/card_text&gt;' : '&lt;card_text&gt;'
    );
}

function formatOcrBlock(text, confidence) {
  const confStr =
    typeof confidence === 'number' && Number.isFinite(confidence) ? String(Math.round(confidence)) : 'N/A';
  return `[画像OCR (conf:${confStr}): <ocr_text>${text}</ocr_text>]`;
}

function formatCardTextBlock(text, kind = 'text') {
  const label = kind === 'pdf' ? '元テキスト(PDF)' : '元テキスト';
  return `[${label}: <card_text>${text}</card_text>]`;
}

function cleanCardText(raw, maxChars = OCR_MAX_TEXT_CHARS) {
  if (!raw) return '';
  const txt = String(raw)
    .replace(/\r/g, '\n')
    .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F]/g, ' ');
  const lines = txt
    .split('\n')
    .map((line) => line.replace(/[ \t]+/g, ' ').trim())
    .filter((l) => l.length > 0);
  let joined = lines.join(' / ').replace(/\s{2,}/g, ' ').trim();
  if (joined.replace(/[^A-Za-z0-9\u3040-\u30FF\u4E00-\u9FFF]/g, '').length < 2) {
    return '';
  }
  joined = escapeOcrBoundaryTags(maskOcrPii(joined));
  if (joined.length > maxChars) {
    const suffix = '…(省略)';
    if (maxChars > suffix.length) {
      return joined.slice(0, maxChars - suffix.length) + suffix;
    }
    return joined.slice(0, maxChars);
  }
  return joined;
}

function parseZipEntriesInMemory(buf) {
  const entries = [];
  if (!Buffer.isBuffer(buf) || buf.length < 22) return entries;
  let eocd = -1;
  const minPos = Math.max(0, buf.length - 65557);
  for (let i = buf.length - 22; i >= minPos; i--) {
    if (buf.readUInt32LE(i) === 0x06054b50 && buf.readUInt16LE(i + 20) === buf.length - (i + 22)) {
      eocd = i;
      break;
    }
  }
  if (eocd === -1) return entries;
  const cdCount = Math.min(buf.readUInt16LE(eocd + 10), 200);
  const cdOffset = buf.readUInt32LE(eocd + 16);
  let pos = cdOffset;
  for (let idx = 0; idx < cdCount && pos + 46 <= buf.length; idx++) {
    if (buf.readUInt32LE(pos) !== 0x02014b50) break;
    const method = buf.readUInt16LE(pos + 10);
    const compSize = buf.readUInt32LE(pos + 20);
    const nameLen = buf.readUInt16LE(pos + 28);
    const extraLen = buf.readUInt16LE(pos + 30);
    const commentLen = buf.readUInt16LE(pos + 32);
    const localOffset = buf.readUInt32LE(pos + 42);
    const name = buf.subarray(pos + 46, pos + 46 + nameLen).toString('utf8');
    pos += 46 + nameLen + extraLen + commentLen;
    if (localOffset + 30 > buf.length || buf.readUInt32LE(localOffset) !== 0x04034b50) continue;
    const lNameLen = buf.readUInt16LE(localOffset + 26);
    const lExtraLen = buf.readUInt16LE(localOffset + 28);
    const dataStart = localOffset + 30 + lNameLen + lExtraLen;
    if (dataStart + compSize > buf.length) continue;
    // Only the 'body' entry is ever used; never expand anything else
    // (zip-bomb guard), and cap the decompressed size.
    if (name !== 'body') continue;
    const compData = buf.subarray(dataStart, dataStart + compSize);
    let data = null;
    try {
      if (method === 0) data = compData.length <= 5 * 1024 * 1024 ? compData : null;
      else if (method === 8)
        data = zlib.inflateRawSync(compData, { maxOutputLength: 5 * 1024 * 1024 });
    } catch {
      data = null;
    }
    entries.push({ name, data });
    break;
  }
  return entries;
}

function extractDirectDataFromLnfragmentJson(parsed) {
  const texts = [];
  const pdfRemoteIds = [];
  const seenText = new Set();
  const seenPdf = new Set();

  if (!parsed || typeof parsed !== 'object') {
    return { rawText: '', pdfRemoteIds };
  }

  const frames = [];
  if (Array.isArray(parsed.entire_body && parsed.entire_body.data && parsed.entire_body.data.frames)) {
    frames.push(...parsed.entire_body.data.frames);
  }
  if (Array.isArray(parsed.frames)) {
    frames.push(...parsed.frames);
  }

  const pushText = (val) => {
    const s = String(val || '').trim();
    if (!s || seenText.has(s)) return;
    seenText.add(s);
    texts.push(s);
  };

  for (const frame of frames) {
    if (!frame || typeof frame !== 'object') continue;
    if (frame.gadgets && frame.gadgets.title && typeof frame.gadgets.title.text === 'string') {
      pushText(frame.gadgets.title.text);
    }
    if (frame.content && typeof frame.content.title === 'string') {
      pushText(frame.content.title);
    }
    if (
      frame.type === 'pdf' &&
      frame.content &&
      frame.content.asset &&
      String(frame.content.asset.extension || '').toLowerCase() === '.pdf' &&
      frame.content.asset.remote_id
    ) {
      const rid = String(frame.content.asset.remote_id).trim();
      if (rid && !seenPdf.has(rid) && pdfRemoteIds.length < 3) {
        seenPdf.add(rid);
        pdfRemoteIds.push(rid);
      }
    }
  }

  return {
    rawText: texts.join('\n'),
    pdfRemoteIds,
  };
}

function extractDirectTextFromLnfragmentBuffer(zipBuf) {
  const entries = parseZipEntriesInMemory(zipBuf);
  const bodyEnt = entries.find((e) => e.name === 'body' && Buffer.isBuffer(e.data));
  if (!bodyEnt) return { rawText: '', pdfRemoteIds: [] };
  try {
    const parsed = JSON.parse(bodyEnt.data.toString('utf8'));
    return extractDirectDataFromLnfragmentJson(parsed);
  } catch {
    return { rawText: '', pdfRemoteIds: [] };
  }
}

async function extractPdfTextFromBuffer(
  buf,
  { maxChars = OCR_MAX_TEXT_CHARS, maxBytes = OCR_MAX_IMAGE_BYTES } = {}
) {
  if (!Buffer.isBuffer(buf) || buf.length === 0 || buf.length > maxBytes) {
    return '';
  }
  if (!buf.subarray(0, 5).toString('latin1').startsWith('%PDF-')) {
    return '';
  }
  try {
    const { extractText } = await import('unpdf');
    const result = await extractText(new Uint8Array(buf), { mergePages: true });
    const raw =
      typeof result === 'string'
        ? result
        : Array.isArray(result && result.text)
          ? result.text.join('\n')
          : String((result && result.text) || '');
    return cleanCardText(raw, maxChars);
  } catch {
    return '';
  }
}

async function extractDirectCardContent({
  fetchLnfragmentFn,
  fetchPdfFn,
  extractPdfFn = extractPdfTextFromBuffer,
  maxBytes = OCR_MAX_IMAGE_BYTES,
  maxChars = OCR_MAX_TEXT_CHARS,
}) {
  try {
    const zipBuf = await fetchLnfragmentFn();
    if (!Buffer.isBuffer(zipBuf) || zipBuf.length === 0 || zipBuf.length > maxBytes) {
      return { directText: '', pdfText: '' };
    }
    const { rawText, pdfRemoteIds } = extractDirectTextFromLnfragmentBuffer(zipBuf);
    const directText = cleanCardText(rawText, maxChars);

    let pdfText = '';
    if (Array.isArray(pdfRemoteIds) && pdfRemoteIds.length > 0 && typeof fetchPdfFn === 'function') {
      const pdfParts = [];
      for (const rid of pdfRemoteIds.slice(0, 2)) {
        try {
          const pdfBuf = await fetchPdfFn(rid);
          if (!Buffer.isBuffer(pdfBuf) || pdfBuf.length === 0 || pdfBuf.length > maxBytes) {
            continue;
          }
          const extracted = await extractPdfFn(pdfBuf, { maxChars, maxBytes });
          if (extracted && !pdfParts.includes(extracted)) {
            pdfParts.push(extracted);
          }
        } catch {
          // PDF取得・抽出失敗は非致命（OCRフォールバックへ委ねる）
        }
      }
      if (pdfParts.length > 0) {
        pdfText = cleanCardText(pdfParts.join(' / '), maxChars);
      }
    }
    return { directText, pdfText };
  } catch {
    return { directText: '', pdfText: '' };
  }
}

function cleanOcrText(raw, maxChars = OCR_MAX_TEXT_CHARS) {
  if (!raw) return '';
  let txt = String(raw)
    .replace(/\r/g, '\n')
    .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F]/g, ' ');
  const lines = txt
    .split('\n')
    .map((line) => {
      let l = line.replace(/[ \t]+/g, ' ').trim();
      // Collapse Tesseract's inter-character spaces between Japanese/CJK characters
      l = l.replace(
        /([\u3000-\u9FFF\uF900-\uFAFF\uFF00-\uFFEF])\s+(?=[\u3000-\u9FFF\uF900-\uFAFF\uFF00-\uFFEF])/g,
        '$1'
      );
      return l;
    })
    .filter((l) => l.length >= 2 && /[A-Za-z0-9\u3040-\u30FF\u4E00-\u9FFF]/.test(l));
  let joined = lines.join(' / ').replace(/\s{2,}/g, ' ').trim();
  if (joined.replace(/[^A-Za-z0-9\u3040-\u30FF\u4E00-\u9FFF]/g, '').length < 2) {
    return '';
  }
  joined = escapeOcrBoundaryTags(maskOcrPii(joined));
  if (joined.length > maxChars) {
    const suffix = '…(省略)';
    if (maxChars > suffix.length) {
      return joined.slice(0, maxChars - suffix.length) + suffix;
    }
    return joined.slice(0, maxChars);
  }
  return joined;
}

function pruneOcrCache(
  cache,
  {
    nowMs = Date.now(),
    maxAgeDays = OCR_CACHE_MAX_AGE_DAYS,
    maxEntries = OCR_CACHE_MAX_ENTRIES,
    schemaVersion = OCR_CACHE_SCHEMA_VERSION,
  } = {}
) {
  const maxAgeMs = maxAgeDays * 86400000;
  const kept = [];
  for (const [hash, entry] of Object.entries(cache || {})) {
    if (!entry || typeof entry !== 'object') continue;
    if (entry.schemaVersion !== schemaVersion) continue;
    const accessStr = entry.lastAccessedAt || entry.updated_at || '';
    const accessMs = Date.parse(accessStr);
    if (!Number.isFinite(accessMs)) continue;
    if (nowMs - accessMs > maxAgeMs) continue;
    kept.push([hash, entry, accessMs]);
  }
  kept.sort((a, b) => b[2] - a[2]);
  return Object.fromEntries(kept.slice(0, maxEntries).map(([h, e]) => [h, e]));
}

function loadOcrCache(cacheFile = OCR_CACHE_FILE, options = {}) {
  try {
    if (!fs.existsSync(cacheFile)) return {};
    const parsed = JSON.parse(fs.readFileSync(cacheFile, 'utf8'));
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      console.warn('WARN: OCRキャッシュの形式が不正なため空キャッシュへフォールバックします。');
      return {};
    }
    return pruneOcrCache(parsed, options);
  } catch {
    console.warn('WARN: OCRキャッシュの読み込みに失敗したため空キャッシュへフォールバックします。');
    return {};
  }
}

function saveOcrCache(cache, cacheFile = OCR_CACHE_FILE, options = {}) {
  const opts =
    typeof options === 'number'
      ? { maxEntries: options }
      : options || {};
  const pruned = pruneOcrCache(cache, opts);
  const dir = path.dirname(cacheFile);
  const tmpFile = path.join(
    dir,
    `.${path.basename(cacheFile)}.tmp.${process.pid}.${crypto.randomBytes(4).toString('hex')}`
  );
  try {
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
    fs.writeFileSync(tmpFile, JSON.stringify(pruned, null, 2) + '\n', {
      encoding: 'utf8',
      mode: 0o600,
    });
    fs.chmodSync(tmpFile, 0o600);
    fs.renameSync(tmpFile, cacheFile);
    fs.chmodSync(cacheFile, 0o600);
  } catch {
    try {
      if (fs.existsSync(tmpFile)) fs.unlinkSync(tmpFile);
    } catch {
      // ignore cleanup error
    }
  }
}

const OVERSIZED_SENTINEL = Symbol('OVERSIZED_IMAGE');

function createLocalOcrRecognizer(options = {}) {
  const langPath = options.langPath || OCR_LANG_PATH;
  const cachePath = options.cachePath || OCR_LANG_CACHE_DIR;
  const recognizeTimeoutMs =
    typeof options.recognizeTimeoutMs === 'number' && options.recognizeTimeoutMs > 0
      ? options.recognizeTimeoutMs
      : 25000;
  const maxRestarts =
    typeof options.maxRestarts === 'number' && options.maxRestarts >= 0
      ? options.maxRestarts
      : 2;
  const createWorkerFn = typeof options.createWorkerFn === 'function' ? options.createWorkerFn : null;
  let workerPromise = null;
  let unavailable = false;
  let restartCount = 0;

  const resetWorker = async () => {
    const prev = workerPromise;
    workerPromise = null;
    if (!prev) return;
    const worker = await prev.catch(() => null);
    if (worker && typeof worker.terminate === 'function') {
      await worker.terminate().catch(() => {});
    }
  };

  const getWorker = async () => {
    if (unavailable) return null;
    if (!workerPromise) {
      workerPromise = (async () => {
        if (createWorkerFn) {
          return createWorkerFn();
        }
        if (!fs.existsSync(path.join(langPath, 'jpn.traineddata.gz'))) {
          unavailable = true;
          return null;
        }
        const { createWorker } = require('tesseract.js');
        fs.mkdirSync(cachePath, { recursive: true, mode: 0o700 });
        fs.chmodSync(cachePath, 0o700);
        return createWorker('jpn', 1, {
          langPath,
          cachePath,
          gzip: true,
        });
      })().catch(() => {
        unavailable = true;
        return null;
      });
    }
    return workerPromise;
  };

  return {
    async recognize(buffer) {
      const worker = await getWorker();
      if (!worker) {
        throw new Error('local OCR worker unavailable');
      }
      let timer = null;
      try {
        const res = await Promise.race([
          worker.recognize(buffer),
          new Promise((_, reject) => {
            timer = setTimeout(() => {
              reject(new Error(`local OCR recognize timed out after ${recognizeTimeoutMs}ms`));
            }, recognizeTimeoutMs);
            if (typeof timer.unref === 'function') timer.unref();
          }),
        ]);
        const text = res && res.data && res.data.text ? res.data.text : '';
        const confidence =
          res && res.data && typeof res.data.confidence === 'number'
            ? Math.round(res.data.confidence)
            : null;
        return { text, confidence };
      } catch (err) {
        await resetWorker();
        if (restartCount < maxRestarts) {
          restartCount += 1;
        } else {
          unavailable = true;
        }
        throw err;
      } finally {
        if (timer) clearTimeout(timer);
      }
    },
    async close() {
      await resetWorker();
    },
  };
}

async function fetchImageBufferWithRetry(requestCtx, url, { timeoutMs = 10000, retries = 1, stats } = {}) {
  let lastErr = null;
  for (let attempt = 0; attempt <= retries; attempt++) {
    try {
      const resp = await requestCtx.get(url, { timeout: timeoutMs });
      if (!resp.ok()) {
        const status = resp.status();
        if (attempt < retries && status >= 500) {
          if (stats) stats.warnings = (stats.warnings || 0) + 1;
          await sleep(300);
          continue;
        }
        return null;
      }
      return await resp.body();
    } catch (err) {
      lastErr = err;
      const msg = String(err && err.message ? err.message : err);
      if (stats) {
        stats.warnings = (stats.warnings || 0) + 1;
        if (/EPIPE/i.test(msg)) {
          stats.epipe_warnings = (stats.epipe_warnings || 0) + 1;
        }
      }
      if (attempt < retries) {
        await sleep(300);
        continue;
      }
    }
  }
  if (lastErr) {
    throw lastErr;
  }
  return null;
}

async function _fetchBufferInPageCore(
  page,
  url,
  {
    credentials = 'include',
    timeoutMs = 10000,
    retries = 1,
    maxBytes = OCR_MAX_IMAGE_BYTES,
    stats = null,
    returnOversizedSentinel = false,
    throwOnError = true,
  } = {}
) {
  let lastErr = null;
  for (let attempt = 0; attempt <= retries; attempt++) {
    try {
      const res = await page.evaluate(
        async ({ targetUrl, credMode, timeout, limitBytes }) => {
          const controller = new AbortController();
          const timer = setTimeout(() => controller.abort(), timeout);
          try {
            const resp = await fetch(targetUrl, {
              credentials: credMode,
              signal: controller.signal,
            });
            if (!resp.ok) {
              return { ok: false, status: resp.status };
            }
            const clen = Number(resp.headers.get('content-length') || 0);
            if (clen > limitBytes) {
              if (resp.body) resp.body.cancel().catch(() => {});
              return { ok: false, status: 200, oversized: true, byteLength: clen };
            }
            let ab;
            if (resp.body && resp.body.getReader) {
              const reader = resp.body.getReader();
              const chunks = [];
              let total = 0;
              for (;;) {
                const { done, value } = await reader.read();
                if (done) break;
                total += value.byteLength;
                if (total > limitBytes) {
                  await reader.cancel().catch(() => {});
                  return { ok: false, status: 200, oversized: true, byteLength: total };
                }
                chunks.push(value);
              }
              const merged = new Uint8Array(total);
              let off = 0;
              for (const c of chunks) {
                merged.set(c, off);
                off += c.byteLength;
              }
              ab = merged.buffer;
            } else {
              ab = await resp.arrayBuffer();
            }
            if (ab.byteLength === 0) {
              return { ok: false, status: 200, empty: true };
            }
            if (ab.byteLength > limitBytes) {
              return { ok: false, status: 200, oversized: true, byteLength: ab.byteLength };
            }
            const bytes = new Uint8Array(ab);
            let binary = '';
            const chunkSize = 0x8000;
            for (let i = 0; i < bytes.length; i += chunkSize) {
              binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunkSize));
            }
            return { ok: true, status: resp.status, base64: btoa(binary) };
          } finally {
            clearTimeout(timer);
          }
        },
        { targetUrl: url, credMode: credentials, timeout: timeoutMs, limitBytes: maxBytes }
      );

      if (res && res.oversized) {
        return returnOversizedSentinel ? OVERSIZED_SENTINEL : null;
      }
      if (res && res.ok && res.base64) {
        return Buffer.from(res.base64, 'base64');
      }
      if (attempt < retries && res && res.status >= 500) {
        if (stats) stats.warnings = (stats.warnings || 0) + 1;
        await sleep(300);
        continue;
      }
      return null;
    } catch (err) {
      lastErr = err;
      const msg = String(err && err.message ? err.message : err);
      if (stats) {
        stats.warnings = (stats.warnings || 0) + 1;
        if (/EPIPE/i.test(msg)) {
          stats.epipe_warnings = (stats.epipe_warnings || 0) + 1;
        }
      }
      if (attempt < retries) {
        await sleep(300);
        continue;
      }
    }
  }
  if (lastErr && throwOnError) {
    throw lastErr;
  }
  return null;
}

async function fetchImageBufferInPage(
  page,
  url,
  { timeoutMs = 10000, retries = 1, maxBytes = OCR_MAX_IMAGE_BYTES, stats } = {}
) {
  return _fetchBufferInPageCore(page, url, {
    credentials: 'include',
    timeoutMs,
    retries,
    maxBytes,
    stats,
    returnOversizedSentinel: true,
    throwOnError: true,
  });
}

async function collectOcrCandidateBuffer({
  jobMeta,
  fetchBufferFn,
  pendingJobs,
  memoryBudget,
  stats,
  maxImageBytes = OCR_MAX_IMAGE_BYTES,
  maxTotalBytes = OCR_MAX_TOTAL_BYTES,
}) {
  if (stats) stats.candidates = (stats.candidates || 0) + 1;
  if (memoryBudget.usedBytes >= maxTotalBytes) {
    if (stats) stats.skipped_memory_limit = (stats.skipped_memory_limit || 0) + 1;
    return false;
  }
  try {
    const buf = await fetchBufferFn();
    if (buf === OVERSIZED_SENTINEL) {
      if (stats) stats.skipped_size = (stats.skipped_size || 0) + 1;
      return false;
    }
    if (!Buffer.isBuffer(buf) || buf.length === 0) {
      if (stats) stats.failed = (stats.failed || 0) + 1;
      return false;
    }
    if (buf.length > maxImageBytes) {
      if (stats) stats.skipped_size = (stats.skipped_size || 0) + 1;
      return false;
    }
    if (memoryBudget.usedBytes + buf.length > maxTotalBytes) {
      if (stats) stats.skipped_memory_limit = (stats.skipped_memory_limit || 0) + 1;
      return false;
    }
    memoryBudget.usedBytes += buf.length;
    pendingJobs.push({ ...jobMeta, buffer: buf });
    return true;
  } catch {
    if (stats) stats.failed = (stats.failed || 0) + 1;
    return false;
  }
}

async function fetchBufferInPageOmitCredentials(
  page,
  url,
  { timeoutMs = 10000, retries = 1, maxBytes = OCR_MAX_IMAGE_BYTES } = {}
) {
  return _fetchBufferInPageCore(page, url, {
    credentials: 'omit',
    timeoutMs,
    retries,
    maxBytes,
    stats: null,
    returnOversizedSentinel: false,
    throwOnError: false,
  });
}

async function processPendingOcrJobs({
  pendingJobs,
  cache,
  stats,
  maxImages = OCR_MAX_IMAGES_PER_RUN,
  maxImageBytes = OCR_MAX_IMAGE_BYTES,
  maxChars = OCR_MAX_TEXT_CHARS,
  recognizeFn,
}) {
  const sortedJobs = sortOcrCandidatesNewestFirst(pendingJobs);
  const entryOcrMap = new Map();
  let cacheMutated = false;
  let confSum = 0;
  let confCount = 0;

  for (const job of sortedJobs) {
    const buf = job.buffer;
    try {
      const ocrRes = await ocrImageBufferWithCache({
        buffer: buf,
        cache,
        stats,
        maxImages,
        maxBytes: maxImageBytes,
        maxChars,
        recognizeFn,
      });
      if (ocrRes.cacheMutated) cacheMutated = true;
      if (typeof ocrRes.confidence === 'number' && Number.isFinite(ocrRes.confidence)) {
        confSum += ocrRes.confidence;
        confCount += 1;
      }
      if (ocrRes.text) {
        const key = `${job.courseTlIndex}:${job.entryIdx}`;
        if (!entryOcrMap.has(key)) entryOcrMap.set(key, []);
        const list = entryOcrMap.get(key);
        if (!list.some((x) => x.text === ocrRes.text)) {
          list.push({ text: ocrRes.text, confidence: ocrRes.confidence });
        }
      }
    } catch {
      if (stats) stats.failed = (stats.failed || 0) + 1;
    } finally {
      job.buffer = null;
    }
  }

  if (stats) {
    stats.avg_confidence = confCount > 0 ? Math.round((confSum / confCount) * 10) / 10 : null;
  }

  return { entryOcrMap, cacheMutated };
}

async function ocrImageBufferWithCache({
  buffer,
  cache,
  stats,
  maxImages = OCR_MAX_IMAGES_PER_RUN,
  maxBytes = OCR_MAX_IMAGE_BYTES,
  maxChars = OCR_MAX_TEXT_CHARS,
  nowIso = nowJstIso(),
  recognizeFn,
}) {
  if (!Buffer.isBuffer(buffer) || buffer.length === 0 || buffer.length > maxBytes) {
    if (stats) stats.skipped_size = (stats.skipped_size || 0) + 1;
    return { text: '', confidence: null, empty: true, cacheMutated: false };
  }
  const hash = crypto.createHash('sha256').update(buffer).digest('hex');
  if (cache && Object.prototype.hasOwnProperty.call(cache, hash)) {
    const entry = cache[hash];
    if (entry && typeof entry === 'object' && entry.schemaVersion === OCR_CACHE_SCHEMA_VERSION) {
      if (stats) stats.cache_hits = (stats.cache_hits || 0) + 1;
      entry.lastAccessedAt = nowIso;
      const cachedText = String(entry.text || '');
      const isEmpty = Boolean(entry.empty) || cachedText === '';
      if (isEmpty && stats) stats.empty_results = (stats.empty_results || 0) + 1;
      return {
        text: cachedText,
        confidence: typeof entry.confidence === 'number' ? entry.confidence : null,
        empty: isEmpty,
        cacheMutated: true,
      };
    }
  }
  if (stats && (stats.processed || 0) >= maxImages) {
    stats.skipped_limit = (stats.skipped_limit || 0) + 1;
    return { text: '', confidence: null, empty: true, cacheMutated: false };
  }
  try {
    if (stats) stats.processed = (stats.processed || 0) + 1;
    const rawRes = await recognizeFn(buffer);
    const rawText = typeof rawRes === 'string' ? rawRes : String((rawRes && rawRes.text) || '');
    const confidence =
      rawRes && typeof rawRes === 'object' && typeof rawRes.confidence === 'number'
        ? Math.round(rawRes.confidence)
        : null;
    const cleaned = cleanOcrText(rawText, maxChars);
    const isEmpty = cleaned === '';
    if (isEmpty && stats) stats.empty_results = (stats.empty_results || 0) + 1;
    if (cache) {
      cache[hash] = {
        schemaVersion: OCR_CACHE_SCHEMA_VERSION,
        text: cleaned,
        empty: isEmpty,
        confidence,
        updated_at: nowIso,
        lastAccessedAt: nowIso,
      };
    }
    return { text: cleaned, confidence, empty: isEmpty, cacheMutated: true };
  } catch {
    if (stats) stats.failed = (stats.failed || 0) + 1;
    return { text: '', confidence: null, empty: true, cacheMutated: false };
  }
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
function urlHost(url) {
  try {
    return new URL(url || '').hostname.toLowerCase();
  } catch {
    return '';
  }
}
function isClassiHost(url) {
  const h = urlHost(url);
  return h === 'classi.jp' || h.endsWith('.classi.jp');
}
function matchApiEntryForCard(card, apiEntries, usedIndices = null, nowDate = new Date(), maxDiffMs = 120000) {
  if (!card || !Array.isArray(apiEntries) || apiEntries.length === 0) return null;
  const cardMs = parseTimelineDateMs(card.dateText, nowDate);
  if (!cardMs) return null;
  let bestIdx = -1;
  let bestDiff = Infinity;
  for (let i = 0; i < apiEntries.length; i++) {
    if (usedIndices && usedIndices.has(i)) continue;
    const entry = apiEntries[i];
    const entryMs = Date.parse(entry && entry.timestamp ? entry.timestamp : '');
    if (!Number.isFinite(entryMs)) continue;
    const diff = Math.abs(entryMs - cardMs);
    if (diff <= maxDiffMs && diff < bestDiff) {
      bestDiff = diff;
      bestIdx = i;
    }
  }
  if (bestIdx < 0) return null;
  if (usedIndices && typeof usedIndices.add === 'function') {
    usedIndices.add(bestIdx);
  }
  return apiEntries[bestIdx];
}

function isLoiloHost(url) {
  const h = urlHost(url);
  return h === 'loilonote.app' || h.endsWith('.loilonote.app') || h === 'loilo.tv' || h.endsWith('.loilo.tv');
}
function isClassiLoginUrl(url) {
  return isClassiHost(url) && (/^https:\/\/(id|auth)\.classi\.jp\//i.test(url || '') || /\/login\b/i.test(url || ''));
}

function isClassiAppUrl(url) {
  return /^https:\/\/platform\.classi\.jp\//i.test(url || '') && !isClassiLoginUrl(url);
}

function isLoiLoLoginUrl(url) {
  return isLoiloHost(url) && /\/login/i.test(url || '');
}

function isLoiLoAppUrl(url) {
  return /^https:\/\/loilonote\.app\//i.test(url || '') && !isLoiLoLoginUrl(url);
}

function isTransientNavigationError(err) {
  const msg = String(err && err.message ? err.message : err);
  return /Execution context was destroyed|Cannot find context with specified id|Frame was detached/i.test(
    msg
  );
}

async function inspectAuthPage(page) {
  for (let attempt = 0; attempt < 3; attempt++) {
    try {
      return await page.evaluate(() => {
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
        const bodyText =
          document.body && document.body.innerText ? document.body.innerText.slice(0, 800) : '';
        const has2fa =
          /認証コード|ワンタイムパスワード|2段階認証|二段階認証|verification code/i.test(bodyText);
        return { url: location.href, title: document.title, inputs, hasCaptcha, has2fa };
      });
    } catch (err) {
      if (!isTransientNavigationError(err) || attempt === 2) {
        throw err;
      }
      await sleep(300);
    }
  }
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
    try {
      const val = await fn();
      if (val) return val;
    } catch (err) {
      if (!isTransientNavigationError(err)) {
        throw err;
      }
    }
    await sleep(intervalMs);
  }
  return null;
}

async function navigateSettled(page, url, waitMs = 2200, retryDelayMs = 1000) {
  try {
    await page.goto(url, { waitUntil: 'commit', timeout: 30000 });
  } catch (err) {
    if (!/Timeout/i.test(String(err && err.message ? err.message : err))) {
      throw err;
    }
    if (retryDelayMs > 0) await sleep(retryDelayMs);
    await page.goto(url, { waitUntil: 'commit', timeout: 30000 });
  }
  await page.waitForLoadState('domcontentloaded', { timeout: 12000 }).catch(() => {});
  await sleep(waitMs);
  await page.waitForLoadState('load', { timeout: 5000 }).catch(() => {});
  await sleep(500);
}

function saveStorageStateSecure(context) {
  const tmpPath = `${STORAGE_STATE_FILE}.tmp-${process.pid}-${crypto.randomBytes(4).toString('hex')}`;
  return context
    .storageState({ path: tmpPath })
    .then(() => {
      fs.chmodSync(tmpPath, 0o600);
      fs.renameSync(tmpPath, STORAGE_STATE_FILE);
      fs.chmodSync(STORAGE_STATE_FILE, 0o600);
    })
    .catch(() => {
      try { fs.unlinkSync(tmpPath); } catch {}
    });
}

function writeFileSecure(filePath, content) {
  const tmpPath = `${filePath}.tmp-${process.pid}-${crypto.randomBytes(4).toString('hex')}`;
  try {
    fs.writeFileSync(tmpPath, content, { encoding: 'utf8', mode: 0o600 });
    fs.chmodSync(tmpPath, 0o600);
    fs.renameSync(tmpPath, filePath);
    fs.chmodSync(filePath, 0o600);
  } catch (err) {
    try { fs.unlinkSync(tmpPath); } catch {}
    throw err;
  }
}

// ============================================================
// Classi ログイン・収集
// ============================================================
async function loginClassiIfNeeded(page, creds) {
  await navigateSettled(page, URLS.CLASSI_HOME, 2500);

  let state = await waitForPageCondition(async () => {
    const s = await inspectAuthPage(page);
    if (isClassiAppUrl(s.url)) return s;
    if (isClassiLoginUrl(s.url) && (s.inputs.length > 0 || s.hasCaptcha || s.has2fa)) return s;
    return null;
  }, 15000, 500);
  if (!state) state = await inspectAuthPage(page);

  if (isClassiAppUrl(state.url)) {
    return { loggedIn: true, url: state.url };
  }
  if (state.hasCaptcha || state.has2fa) {
    return { loggedIn: false, reason: 'captcha_or_2fa', url: state.url };
  }

  if (!isClassiHost(state.url)) {
    return { loggedIn: false, reason: 'unexpected_login_host', url: state.url };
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
    const isPlatformSection = urlHost(url) === 'platform.classi.jp';
    try {
      await navigateSettled(page, url, waitMs);
      const snap = await page.evaluate((limit) => {
        return {
          url: location.href,
          text: (document.body?.innerText || '').slice(0, limit),
        };
      }, maxChars + 1500);
      if (isClassiLoginUrl(snap.url) || !isClassiHost(snap.url)) {
        if (!isPlatformSection && isClassiLoginUrl(snap.url)) {
          result.sections[key] = {
            url: snap.url,
            error: `Sub-service auth redirect at ${key}: ${snap.url}`,
          };
          continue;
        }
        result.status = 'auth_required';
        result.logged_in = false;
        result.final_url = snap.url;
        result.detail = `Session expired during crawl at ${key}: ${snap.url}`;
        return result;
      }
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
          if ((document.body ? document.body.innerText.length : 0) >= 16500) break;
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

    if (isClassiLoginUrl(feedData.url) || !isClassiHost(feedData.url)) {
      result.status = 'auth_required';
      result.logged_in = false;
      result.final_url = feedData.url;
      result.detail = `Session expired during crawl at group2_feed: ${feedData.url}`;
      return result;
    }

    result.sections.group2_feed = {
      url: feedData.url,
      groups: feedData.groups,
      text: cleanClassiText(feedData.text).slice(0, 14000),
    };
    visitedSections.push('校内グループ(新着展開)');
  } catch (err) {
    result.sections.group2_feed = { error: String(err.message || err) };
  }

  const sectionKeys = Object.keys(result.sections);
  const errorKeys = sectionKeys.filter((k) => Boolean(result.sections[k] && result.sections[k].error));
  const criticalKeys = ['notification', 'calendar_todo', 'group2_feed'];
  const criticalErrors = criticalKeys.filter((k) => Boolean(result.sections[k] && result.sections[k].error));
  if (criticalErrors.length >= 2 || (sectionKeys.length > 0 && errorKeys.length * 2 >= sectionKeys.length)) {
    result.status = 'error';
    result.detail = `主要セクション取得失敗 (${errorKeys.join(', ')})`;
    return result;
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
  // SSO (Google/Microsoft) 等の他ホストには資格情報を入力しない。
  if (creds.loiloId && creds.loiloPass && isLoiloHost(state.url)) {
    if (!state.inputs.some((i) => i.type === 'password')) {
      await page
        .evaluate((sel) => {
          const btns = Array.from(document.querySelectorAll(sel));
          const target = btns.find((el) => /ロイロ.*ログイン|ロイロID/i.test(el.innerText || ''));
          if (target) target.click();
        }, SELECTORS.LOILO.LOILO_METHOD_BUTTON)
        .catch(() => {});
      const formState = await waitForPageCondition(async () => {
        const s = await inspectAuthPage(page);
        if (s.hasCaptcha || s.has2fa || s.inputs.some((i) => i.type === 'password')) return s;
        return null;
      }, 10000, 350);
      state = formState || (await inspectAuthPage(page));
    }

    if (state.hasCaptcha || state.has2fa) {
      return { loggedIn: false, reason: 'captcha_or_2fa', url: state.url };
    }

    if (creds.loiloSchoolId) {
      await fillFirstVisible(page, SELECTORS.LOILO.SCHOOL_ID_INPUT, creds.loiloSchoolId);
    }
    const okUser =
      (await fillFirstVisible(page, SELECTORS.LOILO.USER_ID_INPUT, creds.loiloId)) ||
      (await fillFirstVisible(page, SELECTORS.LOILO.USER_ID_FALLBACK_INPUT, creds.loiloId));
    const okPass = await fillFirstVisible(page, SELECTORS.LOILO.PASSWORD_INPUT, creds.loiloPass);
    if (okUser && okPass) {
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
  const ocrEnabled = options.ocrEnabled !== undefined ? Boolean(options.ocrEnabled) : OCR_ENABLED;
  const pastDays = loadSyncWindowPastDays();
  let captureTimelineImages = false;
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
    ocr_stats: {
      enabled: ocrEnabled,
      candidates: 0,
      direct_text: 0,
      direct_pdf: 0,
      ocr_fallback: 0,
      processed: 0,
      cache_hits: 0,
      empty_results: 0,
      extracted: 0,
      avg_confidence: null,
      failed: 0,
      warnings: 0,
      epipe_warnings: 0,
      skipped_limit: 0,
      skipped_size: 0,
      skipped_memory_limit: 0,
    },
  };

  // ロイロ API 認証トークンとタイムライン JSON をメモリ上のみで捕捉（ログ・ファイル出力禁止）
  let loiloAuthToken = '';
  const courseTimelineEntriesMap = new Map();
  const onLoiloApiRequest = (req) => {
    try {
      if (loiloAuthToken) return;
      const u = req.url();
      if (urlHost(u) === 'n.loilo.tv' && /\/api\//.test(u) && /auth_token=/.test(u)) {
        const tok = new URL(u).searchParams.get('auth_token');
        if (tok) loiloAuthToken = tok;
      }
    } catch {
      // ignore URL parse error
    }
  };
  const onLoiloApiResponse = async (res) => {
    try {
      const u = res.url();
      if (!isLoiloHost(u)) return;
      const m = u.match(/\/api\/courses\/(\d+)\/timeline_entries/);
      if (m && res.status() === 200) {
        const d = await res.json().catch(() => null);
        if (d && Array.isArray(d.entries)) {
          courseTimelineEntriesMap.set(m[1], d.entries);
        }
      }
    } catch {
      // ignore non-JSON or transient capture errors
    }
  };

  let ocrCache = {};
  let ocrCacheMutated = false;
  let ocrRecognizer = null;
  const pendingOcrJobs = [];
  const ocrMemoryBudget = { usedBytes: 0 };
  let ocrOrderCounter = 0;

  // ブラウザ実通信からサムネイル画像バイナリをメモリ上へ直接捕捉（追加ネットワーク通信・aborted回避）
  const courseResponseBuffers = new Map();
  let courseResponseBytes = 0;
  let imageListenerAttached = false;
  const onImageResponse = async (res) => {
    if (!ocrEnabled || !captureTimelineImages) return;
    try {
      if (res.status() !== 200) return;
      const u = res.url();
      if (!/^https?:\/\//.test(u) || !isLoiloHost(u)) return;
      const ct = String(res.headers()['content-type'] || '').toLowerCase();
      if (!ct.startsWith('image/')) return;
      if (courseResponseBytes >= OCR_MAX_TOTAL_BYTES) return;
      const clen = Number(res.headers()['content-length'] || 0);
      if (clen > OCR_MAX_IMAGE_BYTES) return;
      const buf = await res.body();
      if (!Buffer.isBuffer(buf) || buf.length === 0 || buf.length > OCR_MAX_IMAGE_BYTES) return;
      if (courseResponseBytes + buf.length > OCR_MAX_TOTAL_BYTES) return;
      if (!courseResponseBuffers.has(u)) {
        courseResponseBuffers.set(u, buf);
        courseResponseBytes += buf.length;
      }
    } catch {
      // 応答捕捉失敗時はページ内 fetch フォールバックに任せる
    }
  };

  page.on('request', onLoiloApiRequest);
  page.on('response', onLoiloApiResponse);

  try {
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

    ocrCache = ocrEnabled ? loadOcrCache(OCR_CACHE_FILE) : {};
    ocrRecognizer = ocrEnabled ? createLocalOcrRecognizer() : null;
    if (ocrEnabled) {
      page.on('response', onImageResponse);
      imageListenerAttached = true;
    }
    for (let i = 0; i < total; i++) {
      courseResponseBuffers.clear();
      courseResponseBytes = 0;
      const meta = courseList.items[i];
      try {
        captureTimelineImages = true;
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
          let tlCards = [];
          const tlTab = Array.from(document.querySelectorAll(tabSel)).find((t) =>
            t.innerText.includes('タイムライン')
          );
          if (tlTab) {
            tlTab.click();
            await wait(750);
            tlRaw = document.body ? document.body.innerText : '';
            tlCards = Array.from(document.querySelectorAll('.timelineEntry'))
              .slice(0, 10)
              .map((el) => {
                const dateText = (el.querySelector('.timelineDate')?.innerText || '').trim();
                const displayName = (el.querySelector('.timelineDisplayName')?.innerText || '').trim();
                const desc = (el.querySelector('.timelineEntryDesc')?.innerText || '').trim();
                const thumbUrls = Array.from(
                  el.querySelectorAll(
                    '.timelineEntryThumb img.documentThumbnailImage, .documentThumbnail img'
                  )
                )
                  .filter((img) => {
                    const src = img.currentSrc || img.src || '';
                    return (
                      /^https?:\/\//.test(src) &&
                      img.complete &&
                      img.naturalWidth >= 64 &&
                      img.naturalHeight >= 64
                    );
                  })
                  .map((img) => img.currentSrc || img.src);
                return {
                  dateText,
                  displayName,
                  desc,
                  thumbUrls: Array.from(new Set(thumbUrls)).slice(0, 2),
                };
              });
          }
          return { courseId, subRaw, tlRaw, tlCards };
        },
        { idx: i, courseSel: SELECTORS.LOILO.COURSE_ITEM, tabSel: SELECTORS.LOILO.COURSE_MENU_TAB }
      );
      captureTimelineImages = false;

      if (!courseData || courseData.missing) {
        const curUrl = typeof page.url === 'function' ? page.url() : '';
        if (isLoiLoLoginUrl(curUrl)) {
          result.status = 'auth_required';
          result.logged_in = false;
          result.final_url = curUrl;
          result.detail = `Session expired during Loilo crawl (${curUrl}) (HEADLESS=false node fetch_school.js --login-loilo で再ログイン可能)`;
          return result;
        }
        continue;
      }
      result.visited_courses.push(meta.name);

      const subMain = extractLoiLoMainArea(courseData.subRaw);
      const activeBoxes = parseLoiLoRecentSubmissionBoxes(subMain, { pastDays });

      for (const box of activeBoxes) {
        const boxDetail = await page.evaluate(
          async ({ targetTitle, tabSel }) => {
            const wait = (ms) => new Promise((r) => setTimeout(r, ms));
            const subTab = Array.from(document.querySelectorAll(tabSel)).find((t) =>
              t.innerText.includes('提出箱')
            );
            if (subTab) {
              subTab.click();
              for (let w = 0; w < 6; w++) {
                await wait(100);
                if (!/\/_\/\d+\/submissions\/\d+/.test(location.href)) break;
              }
              await wait(250);
            }
            const beforeUrl = location.href;
            const candidates = Array.from(document.querySelectorAll('div, span, p, a, button, li')).filter(
              (el) =>
                el.offsetParent !== null &&
                !el.closest('.courseListItem, .courseMenu, .courseMenuTab')
            );
            const boxEl =
              candidates.find(
                (el) =>
                  el.children.length === 0 &&
                  el.textContent &&
                  el.textContent.trim() === targetTitle
              ) ||
              candidates.find(
                (el) => el.innerText && el.innerText.trim() === targetTitle
              );
            let navigated = false;
            if (boxEl) {
              boxEl.click();
              for (let w = 0; w < 15; w++) {
                await wait(100);
                if (
                  /\/_\/\d+\/submissions\/\d+/.test(location.href) &&
                  location.href !== beforeUrl
                ) {
                  navigated = true;
                  break;
                }
              }
              if (navigated) {
                await wait(250);
              }
            }
            return {
              url: location.href,
              body: document.body ? document.body.innerText : '',
              navigated,
            };
          },
          { targetTitle: box.title, tabSel: SELECTORS.LOILO.COURSE_MENU_TAB }
        );

        const subMatch = boxDetail.navigated
          ? (boxDetail.url || '').match(/\/_\/(\d+)\/submissions\/(\d+)/)
          : null;
        const detailLoaded = Boolean(subMatch);
        const externalId = subMatch ? `${subMatch[1]}-sub-${subMatch[2]}` : '';
        const detailMain = detailLoaded ? extractLoiLoMainArea(boxDetail.body) : '';

        const submitted = detectLoiLoBoxSubmitted(detailMain, result.student_name, {
          isClosed: Boolean(box.is_closed),
          badge: meta.badge,
          detailLoaded,
        });

        result.active_submissions.push({
          course: meta.name,
          course_id: courseData.courseId,
          badge: meta.badge,
          title: box.title,
          deadline_text: box.deadline_text,
          external_id: externalId,
          url: boxDetail.url,
          submitted,
          is_closed: Boolean(box.is_closed),
          detail_loaded: detailLoaded,
          ...(box.is_closed && !detailLoaded ? { submission_verified: false } : {}),
        });
      }

      const recentLines = [];
      const recentCards = (courseData.tlCards || [])
        .filter((card) => isRecentTimelineEntry(card.dateText))
        .slice(0, 3);

      const courseTlIndex = result.recent_timeline.length;
      if (recentCards.length > 0) {
        const jstNowForApi = new Date(Date.now() + 9 * 60 * 60 * 1000);
        const todayJstUtc = Date.UTC(
          jstNowForApi.getUTCFullYear(),
          jstNowForApi.getUTCMonth(),
          jstNowForApi.getUTCDate()
        );
        const apiEntries = (courseTimelineEntriesMap.get(String(courseData.courseId || '')) || []).filter(
          (e) => {
            const ms = Date.parse(e && e.timestamp ? e.timestamp : '');
            if (!Number.isFinite(ms)) return false;
            const eJst = new Date(ms + 9 * 60 * 60 * 1000);
            const eUtc = Date.UTC(eJst.getUTCFullYear(), eJst.getUTCMonth(), eJst.getUTCDate());
            const diffDays = (todayJstUtc - eUtc) / 86400000;
            return diffDays >= -1 && diffDays <= 10;
          }
        );

        const usedApiIndices = new Set();
        for (let cardPos = 0; cardPos < recentCards.length; cardPos++) {
          const card = recentCards[cardPos];
          const descLines = String(card.desc || '')
            .split('\n')
            .map((l) => l.trim())
            .filter(Boolean);
          const isGroup = descLines.some((l) => /^他\d+人/.test(l));
          const sender = card.displayName || descLines[0] || '';
          const target = isGroup ? '全体共有' : descLines[descLines.length - 1] || '';
          const entryIdx = recentLines.length;
          let entryLine = `${card.dateText} (${sender} -> ${target})`;

          // Phase 3 (分岐A): まず .lnfragment JSON 元テキスト・PDFテキスト層の直抜きを試行
          let gotDirectContent = false;
          const apiEntry = matchApiEntryForCard(card, apiEntries, usedApiIndices);
          const docId = apiEntry && apiEntry.share && apiEntry.share.document && apiEntry.share.document.id;
          if (ocrEnabled && docId && loiloAuthToken) {
            const directRes = await extractDirectCardContent({
              fetchLnfragmentFn: () =>
                fetchBufferInPageOmitCredentials(
                  page,
                  `https://n.loilo.tv/api/documents/${encodeURIComponent(docId)}?auth_token=${encodeURIComponent(loiloAuthToken)}`,
                  { timeoutMs: 10000, retries: 1, maxBytes: OCR_MAX_IMAGE_BYTES }
                ),
              fetchPdfFn: async (rid) => {
                for (const ep of [
                  `https://n.loilo.tv/api/generic_files/${encodeURIComponent(rid)}?auth_token=${encodeURIComponent(loiloAuthToken)}`,
                  `https://n.loilo.tv/api/documents/${encodeURIComponent(rid)}?auth_token=${encodeURIComponent(loiloAuthToken)}`,
                ]) {
                  const b = await fetchBufferInPageOmitCredentials(page, ep, {
                    timeoutMs: 10000,
                    retries: 0,
                    maxBytes: OCR_MAX_IMAGE_BYTES,
                  });
                  if (b) return b;
                }
                return null;
              },
              maxBytes: OCR_MAX_IMAGE_BYTES,
              maxChars: OCR_MAX_TEXT_CHARS,
            });
            const directBlocks = [];
            if (directRes.directText) {
              result.ocr_stats.direct_text += 1;
              directBlocks.push(formatCardTextBlock(directRes.directText, 'text'));
            }
            if (directRes.pdfText) {
              result.ocr_stats.direct_pdf += 1;
              directBlocks.push(formatCardTextBlock(directRes.pdfText, 'pdf'));
            }
            if (directBlocks.length > 0) {
              gotDirectContent = true;
              result.ocr_stats.candidates += 1;
              result.ocr_stats.extracted += 1;
              entryLine += ` ${directBlocks.join(' ')}`;
            }
          }

          recentLines.push(entryLine);

          // 元テキストが取得できなかった画像・写真カードのみローカル OCR へフォールバック
          if (!gotDirectContent && ocrEnabled && Array.isArray(card.thumbUrls) && card.thumbUrls.length > 0) {
            result.ocr_stats.ocr_fallback += 1;
            const tsMs = parseTimelineDateMs(card.dateText);
            for (const thumbUrl of card.thumbUrls) {
              // 一次経路: ブラウザ実通信キャッシュ(page.on('response')) / フォールバック: ページ内fetch
              await collectOcrCandidateBuffer({
                jobMeta: {
                  courseTlIndex,
                  entryIdx,
                  dateText: card.dateText,
                  timestampMs: tsMs,
                  orderIndex: ocrOrderCounter++,
                },
                fetchBufferFn: async () => {
                  const captured = courseResponseBuffers.get(thumbUrl);
                  if (Buffer.isBuffer(captured) && captured.length > 0) {
                    return captured;
                  }
                  if (!isLoiloHost(thumbUrl)) return null;
                  return fetchImageBufferInPage(page, thumbUrl, {
                    timeoutMs: 10000,
                    retries: 1,
                    maxBytes: OCR_MAX_IMAGE_BYTES,
                    stats: result.ocr_stats,
                  });
                },
                pendingJobs: pendingOcrJobs,
                memoryBudget: ocrMemoryBudget,
                stats: result.ocr_stats,
                maxImageBytes: OCR_MAX_IMAGE_BYTES,
                maxTotalBytes: OCR_MAX_TOTAL_BYTES,
              });
            }
          }
        }
      } else {
        const tlMain = extractLoiLoMainArea(courseData.tlRaw);
        const tlLines = tlMain
          .split('\n')
          .map((l) => l.trim())
          .filter(Boolean);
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
      }

      if (recentLines.length > 0) {
        result.recent_timeline.push({
          course: meta.name,
          course_id: courseData.courseId,
          entries: recentLines,
        });
      }
      } catch (courseErr) {
        captureTimelineImages = false;
        const curUrl = typeof page.url === 'function' ? page.url() : '';
        if (isLoiLoLoginUrl(curUrl)) {
          result.status = 'auth_required';
          result.logged_in = false;
          result.final_url = curUrl;
          result.detail = `Session expired during Loilo crawl (${curUrl}) (HEADLESS=false node fetch_school.js --login-loilo で再ログイン可能)`;
          return result;
        }
        const errMsg = String(courseErr && courseErr.message ? courseErr.message : courseErr);
        console.error(`WARN: fetchLoilo course[${i}] failed; continuing (${errMsg})`);
      }
    }

    if (result.visited_courses.length === 0) {
      const curUrl = typeof page.url === 'function' ? page.url() : '';
      if (isLoiLoLoginUrl(curUrl)) {
        result.status = 'auth_required';
        result.logged_in = false;
        result.final_url = curUrl;
        result.detail = `Session expired during Loilo crawl (${curUrl}) (HEADLESS=false node fetch_school.js --login-loilo で再ログイン可能)`;
        return result;
      }
      result.status = 'error';
      result.detail = '0科目しか巡回できませんでした（巡回中の画面遷移または要素消失）';
      return result;
    }

    // 全科目巡回完了後、保持済み候補を投稿日時の新しい順（降順）にソートして上限付きで直列OCRを実行
    if (ocrEnabled && ocrRecognizer && pendingOcrJobs.length > 0) {
      const { entryOcrMap, cacheMutated } = await processPendingOcrJobs({
        pendingJobs: pendingOcrJobs,
        cache: ocrCache,
        stats: result.ocr_stats,
        maxImages: OCR_MAX_IMAGES_PER_RUN,
        maxImageBytes: OCR_MAX_IMAGE_BYTES,
        maxChars: OCR_MAX_TEXT_CHARS,
        recognizeFn: (b) => ocrRecognizer.recognize(b),
      });
      if (cacheMutated) ocrCacheMutated = true;

      for (const [key, items] of entryOcrMap.entries()) {
        const [cIdxStr, eIdxStr] = key.split(':');
        const cObj = result.recent_timeline[Number(cIdxStr)];
        if (!cObj || !Array.isArray(cObj.entries) || !cObj.entries[Number(eIdxStr)]) continue;
        result.ocr_stats.extracted += 1;
        const blocks = items.map((it) => formatOcrBlock(it.text, it.confidence)).join(' ');
        cObj.entries[Number(eIdxStr)] += ` ${blocks}`;
      }
    }
  } finally {
    captureTimelineImages = false;
    if (typeof page.off === 'function') {
      page.off('request', onLoiloApiRequest);
      page.off('response', onLoiloApiResponse);
      if (imageListenerAttached) {
        page.off('response', onImageResponse);
      }
    }
    loiloAuthToken = '';
    courseTimelineEntriesMap.clear();
    courseResponseBuffers.clear();
    courseResponseBytes = 0;
    for (const job of pendingOcrJobs) {
      job.buffer = null;
    }
    pendingOcrJobs.length = 0;
    if (ocrRecognizer) {
      await ocrRecognizer.close().catch(() => {});
    }
    if (ocrCacheMutated) {
      saveOcrCache(ocrCache, OCR_CACHE_FILE);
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

const PROXY_ENV_KEYS = [
  'HTTPS_PROXY',
  'https_proxy',
  'HTTP_PROXY',
  'http_proxy',
  'ALL_PROXY',
  'all_proxy',
];

const CA_CERT_ENV_KEYS = [
  'NODE_EXTRA_CA_CERTS',
  'SSL_CERT_FILE',
  'REQUESTS_CA_BUNDLE',
  'CURL_CA_BUNDLE',
];

function safeDecodeURIComponent(value) {
  if (!value) return '';
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

function parseProxyFromEnv(env = process.env) {
  let parsedProxy = null;
  let sourceKey = '';
  for (const key of PROXY_ENV_KEYS) {
    const rawCandidate = env[key];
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
      sourceKey = key;
      break;
    } catch {
      console.warn('WARN: プロキシURLの解析に失敗したためスキップします。');
    }
  }

  if (!parsedProxy) {
    return null;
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

  if (parsedProxy.username !== '' || parsedProxy.password !== '') {
    proxy.username = safeDecodeURIComponent(parsedProxy.username);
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

  return { proxy, sourceKey, protocol: normalizedProtocol };
}

function buildProxyConfig(env = process.env) {
  const resolved = parseProxyFromEnv(env);
  return resolved ? resolved.proxy : undefined;
}

function sanitizeBrowserEnv(env = process.env) {
  const cleaned = { ...env };
  for (const key of [...PROXY_ENV_KEYS, 'NO_PROXY', 'no_proxy']) {
    delete cleaned[key];
  }
  for (const key of Object.keys(cleaned)) {
    if (
      (/(_PASS|_PASSWORD|_ID|_TOKEN|_SECRET|API_KEY)$/i.test(key) && /CLASSI|LOILO/i.test(key)) ||
      /(_PASS|_PASSWORD|_TOKEN|_SECRET|API_KEY|PRIVATE_KEY|ACCESS_KEY)$/i.test(key)
    ) {
      delete cleaned[key];
    }
  }
  return cleaned;
}

function shouldIgnoreHttpsErrors(env = process.env) {
  const explicit = String(env.IGNORE_HTTPS_ERRORS || '').trim().toLowerCase();
  if (explicit === 'true' || explicit === '1') return true;
  if (explicit === 'false' || explicit === '0') return false;

  const hasCustomCa = CA_CERT_ENV_KEYS.some((key) => String(env[key] || '').trim() !== '');
  if (!hasCustomCa) return false;
  return Boolean(parseProxyFromEnv(env));
}

function buildLaunchOptions(env = process.env, headless = HEADLESS) {
  const options = { headless };
  const proxy = buildProxyConfig(env);
  if (proxy) {
    options.proxy = proxy;
  }
  return options;
}

function buildBrowserLaunchOptions(env = process.env, headless = HEADLESS) {
  const options = buildLaunchOptions(env, headless);
  options.env = sanitizeBrowserEnv(env);
  return options;
}

function buildBasicProxyAuthHeader(username, password) {
  const token = Buffer.from(`${username || ''}:${password || ''}`, 'utf8').toString('base64');
  return `Basic ${token}`;
}

function extractAuthScheme(headerValue) {
  if (!headerValue) return 'none';
  const first = String(headerValue).split(',')[0].trim();
  const scheme = first.split(/\s+/)[0] || '';
  return /^[A-Za-z0-9._-]+$/.test(scheme) ? scheme : 'unknown';
}

function sanitizeStatusMessage(msg) {
  return String(msg || '')
    .replace(/[\r\n]+/g, ' ')
    .trim()
    .slice(0, 80);
}

function startLocalProxyRelay(upstreamProxy) {
  const upstreamUrl = new URL(upstreamProxy.server);
  const upstreamIsTls = upstreamUrl.protocol === 'https:';
  const upstreamHost = upstreamUrl.hostname.replace(/^\[|\]$/g, '');
  const upstreamPort = Number(upstreamUrl.port) || (upstreamIsTls ? 443 : 80);
  const hasAuth =
    upstreamProxy.username !== undefined || upstreamProxy.password !== undefined;
  const authHeader = hasAuth
    ? buildBasicProxyAuthHeader(upstreamProxy.username, upstreamProxy.password)
    : null;

  const activeSockets = new Set();
  const trackSocket = (sock) => {
    activeSockets.add(sock);
    sock.once('close', () => activeSockets.delete(sock));
    return sock;
  };

  const connectUpstreamSocket = () =>
    trackSocket(
      upstreamIsTls
        ? tls.connect({
            host: upstreamHost,
            port: upstreamPort,
            ...(net.isIP(upstreamHost) ? {} : { servername: upstreamHost }),
          })
        : net.connect({ host: upstreamHost, port: upstreamPort })
    );

  const server = http.createServer((clientReq, clientRes) => {
    const headers = { ...clientReq.headers };
    if (authHeader) {
      headers['proxy-authorization'] = authHeader;
    }
    const requestFn = upstreamIsTls ? https.request : http.request;
    const upstreamReq = requestFn(
      {
        host: upstreamHost,
        port: upstreamPort,
        method: clientReq.method,
        path: clientReq.url,
        headers,
        ...(upstreamIsTls ? { servername: net.isIP(upstreamHost) ? '' : upstreamHost } : {}),
      },
      (upstreamRes) => {
        if (clientRes.destroyed || clientRes.writableEnded) {
          upstreamRes.resume();
          return;
        }
        const statusCode = upstreamRes.statusCode || 502;
        if (statusCode === 403 || statusCode === 407 || statusCode >= 500) {
          console.error(
            `WARN: [proxy-relay] HTTP ${clientReq.method} rejected by upstream proxy: status=${statusCode} auth-scheme=${extractAuthScheme(upstreamRes.headers['proxy-authenticate'])}`
          );
        }
        clientRes.writeHead(statusCode, upstreamRes.headers);
        upstreamRes.on('error', () => {
          if (!clientRes.destroyed) clientRes.destroy();
        });
        upstreamRes.pipe(clientRes);
      }
    );
    upstreamReq.setTimeout(15000, () => {
      upstreamReq.destroy(Object.assign(new Error('upstream HTTP timeout'), { code: 'ETIMEDOUT' }));
    });
    const abortUpstream = () => {
      if (!upstreamReq.destroyed) {
        upstreamReq.destroy();
      }
    };
    clientReq.on('aborted', abortUpstream);
    clientReq.on('error', abortUpstream);
    clientRes.on('error', abortUpstream);
    clientRes.on('close', () => {
      if (!clientRes.writableEnded) {
        abortUpstream();
      }
    });
    upstreamReq.on('error', (err) => {
      if (clientRes.destroyed || clientRes.writableEnded) return;
      console.error(`WARN: [proxy-relay] upstream HTTP error: ${err.code || 'UPSTREAM_ERROR'}`);
      if (!clientRes.headersSent) {
        clientRes.writeHead(err && err.code === 'ETIMEDOUT' ? 504 : 502);
      }
      clientRes.end();
    });
    clientReq.pipe(upstreamReq);
  });

  server.on('connection', (sock) => {
    trackSocket(sock);
  });

  server.on('connect', (req, clientSocket, head) => {
    trackSocket(clientSocket);
    const target = String(req.url || '');
    if (!target || /[\r\n]/.test(target)) {
      clientSocket.end('HTTP/1.1 400 Bad Request\r\n\r\n');
      return;
    }

    const upstreamSocket = connectUpstreamSocket();
    let settled = false;
    let responseBuf = Buffer.alloc(0);

    const failClient = (statusLine) => {
      if (settled) return;
      settled = true;
      if (!clientSocket.destroyed) {
        clientSocket.end(`${statusLine}\r\n\r\n`);
      }
      if (!upstreamSocket.destroyed) {
        upstreamSocket.destroy();
      }
    };

    upstreamSocket.setTimeout(10000, () => {
      console.error(`WARN: [proxy-relay] CONNECT ${target} timed out`);
      failClient('HTTP/1.1 504 Gateway Timeout');
    });

    upstreamSocket.on('error', (err) => {
      if (!clientSocket.destroyed) {
        console.error(
          `WARN: [proxy-relay] CONNECT ${target} socket error: ${err.code || 'UPSTREAM_ERROR'}`
        );
      }
      failClient('HTTP/1.1 502 Bad Gateway');
    });

    upstreamSocket.on('close', () => {
      if (!settled) {
        console.error(`WARN: [proxy-relay] CONNECT ${target} closed before tunnel established`);
        failClient('HTTP/1.1 502 Bad Gateway');
      } else if (!clientSocket.destroyed) {
        clientSocket.end();
      }
    });

    clientSocket.on('error', () => {
      settled = true;
      if (!upstreamSocket.destroyed) {
        upstreamSocket.destroy();
      }
    });

    clientSocket.on('close', () => {
      settled = true;
      if (!upstreamSocket.destroyed) {
        upstreamSocket.destroy();
      }
    });

    const connectEvent = upstreamIsTls ? 'secureConnect' : 'connect';
    upstreamSocket.once(connectEvent, () => {
      const lines = [
        `CONNECT ${target} HTTP/1.1`,
        `Host: ${target}`,
        'Proxy-Connection: Keep-Alive',
      ];
      if (authHeader) {
        lines.push(`Proxy-Authorization: ${authHeader}`);
      }
      upstreamSocket.write(`${lines.join('\r\n')}\r\n\r\n`);
    });

    const onData = (chunk) => {
      if (settled || clientSocket.destroyed) {
        upstreamSocket.removeListener('data', onData);
        return;
      }
      responseBuf = Buffer.concat([responseBuf, chunk]);
      const headerEnd = responseBuf.indexOf('\r\n\r\n');
      if (headerEnd === -1) {
        if (responseBuf.length > 16384) {
          console.error(`WARN: [proxy-relay] CONNECT ${target} upstream response header too large`);
          failClient('HTTP/1.1 502 Bad Gateway');
        }
        return;
      }
      upstreamSocket.removeListener('data', onData);
      const headerText = responseBuf.subarray(0, headerEnd).toString('latin1');
      const remainder = responseBuf.subarray(headerEnd + 4);
      const [statusLine, ...headerLines] = headerText.split('\r\n');
      const statusMatch = statusLine.match(/^HTTP\/\d\.\d\s+(\d{3})\s*(.*)$/i);
      const statusCode = statusMatch ? Number(statusMatch[1]) : 502;
      const statusMsg = statusMatch ? sanitizeStatusMessage(statusMatch[2]) : 'Bad Gateway';

      if (statusCode === 200) {
        settled = true;
        upstreamSocket.setTimeout(0);
        clientSocket.write('HTTP/1.1 200 Connection Established\r\n\r\n');
        if (head && head.length > 0) upstreamSocket.write(head);
        if (remainder.length > 0) clientSocket.write(remainder);
        upstreamSocket.pipe(clientSocket);
        clientSocket.pipe(upstreamSocket);
      } else {
        const authLine = headerLines.find((l) => /^proxy-authenticate:/i.test(l)) || '';
        const authScheme = extractAuthScheme(authLine.replace(/^proxy-authenticate:\s*/i, ''));
        console.error(
          `WARN: [proxy-relay] CONNECT ${target} rejected by upstream proxy: HTTP ${statusCode}${statusMsg ? ` ${statusMsg}` : ''} (auth-scheme=${authScheme})`
        );
        failClient(`HTTP/1.1 ${statusCode}${statusMsg ? ` ${statusMsg}` : ''}`);
      }
    };
    upstreamSocket.on('data', onData);
  });

  return new Promise((resolve, reject) => {
    const onStartupError = (err) => reject(err);
    server.once('error', onStartupError);
    server.listen(0, '127.0.0.1', () => {
      server.removeListener('error', onStartupError);
      server.on('error', (err) => {
        console.error(`WARN: [proxy-relay] server error: ${err && err.code ? err.code : 'SERVER_ERROR'}`);
      });
      const addr = server.address();
      resolve({
        serverUrl: `http://127.0.0.1:${addr.port}`,
        close: () =>
          new Promise((done) => {
            for (const sock of activeSockets) {
              sock.destroy();
            }
            activeSockets.clear();
            if (typeof server.closeAllConnections === 'function') {
              server.closeAllConnections();
            }
            server.close(() => done());
          }),
      });
    });
  });
}

async function launchBrowser() {
  const resolved = parseProxyFromEnv(process.env);
  const baseOptions = { headless: HEADLESS, env: sanitizeBrowserEnv(process.env) };
  let relay = null;

  if (resolved) {
    const { proxy, sourceKey, protocol } = resolved;
    const hasAuth = proxy.username !== undefined || proxy.password !== undefined;
    const isHttpProxy = protocol === 'http:' || protocol === 'https:';
    const useRelay = isHttpProxy && hasAuth && process.env.PROXY_RELAY !== 'false';

    if (!isHttpProxy && hasAuth) {
      console.warn(
        `WARN: ${sourceKey} は認証付き ${protocol} プロキシですが、Chromium は SOCKS 認証に非対応です（HTTP/HTTPS プロキシの利用を推奨）。`
      );
    }

    if (useRelay) {
      relay = await startLocalProxyRelay(proxy);
      baseOptions.proxy = {
        server: relay.serverUrl,
        ...(proxy.bypass ? { bypass: proxy.bypass } : {}),
      };
    } else {
      baseOptions.proxy = proxy;
    }

    console.error(
      `INFO: proxy enabled (source=${sourceKey}, protocol=${protocol}, host=${new URL(proxy.server).host}, auth=${hasAuth ? 'yes' : 'no'}, relay=${useRelay ? 'yes' : 'no'}, bypass=${proxy.bypass ? 'yes' : 'no'})`
    );
  }

  const launchWith = async (opts) => {
    try {
      return await chromium.launch(opts);
    } catch (err) {
      if (relay) await relay.close().catch(() => {});
      throw err;
    }
  };

  if (process.env.PLAYWRIGHT_EXECUTABLE_PATH) {
    const browser = await launchWith({
      ...baseOptions,
      executablePath: process.env.PLAYWRIGHT_EXECUTABLE_PATH,
    });
    return { browser, relay };
  }
  if (process.env.PLAYWRIGHT_CHANNEL) {
    const browser = await launchWith({
      ...baseOptions,
      channel: process.env.PLAYWRIGHT_CHANNEL,
    });
    return { browser, relay };
  }
  try {
    const browser = await chromium.launch(baseOptions);
    return { browser, relay };
  } catch (err) {
    // macOS 13 等で Playwright 同梱 Chromium が未導入の場合はシステム Chrome へフォールバック
    try {
      const browser = await chromium.launch({ ...baseOptions, channel: 'chrome' });
      return { browser, relay };
    } catch {
      if (relay) await relay.close().catch(() => {});
      throw err;
    }
  }
}

function computeContentHash(classi, loilo) {
  const { ocr_stats: _ignoredOcrStats, ...loiloForHash } = loilo || {};
  const stableHashInput = JSON.stringify({ classi, loilo: loiloForHash })
    .replace(/見ました(?:\\n|\s)*既読(?:(?:\\n|\s)*\d+){0,2}/g, '見ました\\n既読')
    .replace(/既読(?:\\n|\s)*\d+(?:\\n|\s)*人?/g, '既読')
    .replace(/未読[:：]?(?:\\n|\s)*\d+(?:\\n|\s)*件?/g, '未読')
    .replace(/\d+(?:\\n|\s)*件のコメント/g, 'コメント')
    .replace(/閲覧数(?:\\n|\s)*\d+/g, '閲覧数')
    .replace(/\d+(?:秒|分|時間)前/g, '直前');
  return crypto.createHash('sha256').update(stableHashInput).digest('hex').slice(0, 16);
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

  const { browser, relay } = await launchBrowser();
  const major = (browser.version() || '133.0.0.0').split('.')[0];
  const uaPlatform =
    process.platform === 'darwin' ? 'Macintosh; Intel Mac OS X 10_15_7' : 'X11; Linux x86_64';
  const cleanUA = `Mozilla/5.0 (${uaPlatform}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${major}.0.0.0 Safari/537.36`;

  const ignoreHttpsErrors = shouldIgnoreHttpsErrors(process.env);
  const contextOptions = {
    locale: 'ja-JP',
    timezoneId: 'Asia/Tokyo',
    userAgent: cleanUA,
    ...(ignoreHttpsErrors ? { ignoreHTTPSErrors: true } : {}),
  };
  if (ignoreHttpsErrors) {
    console.error(
      'INFO: ignoreHTTPSErrors enabled for Chromium context (custom CA proxy environment)'
    );
  }
  if (fs.existsSync(STORAGE_STATE_FILE)) {
    try {
      JSON.parse(fs.readFileSync(STORAGE_STATE_FILE, 'utf8'));
      contextOptions.storageState = STORAGE_STATE_FILE;
    } catch {
      console.error('WARN: storage state corrupt; starting with fresh context');
      try { fs.renameSync(STORAGE_STATE_FILE, `${STORAGE_STATE_FILE}.corrupt`); } catch {}
    }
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

    const classiPage = page;
    const loiloPage = await context.newPage();
    loiloPage.setDefaultTimeout(30000);

    // 不要アセット（フォント・メディア・CSS）を遮断して高速化
    const blockNonEssential = (route) => {
      const rt = route.request().resourceType();
      if (rt === 'font' || rt === 'media') return route.abort();
      return route.continue();
    };
    await classiPage.route('**/*', blockNonEssential).catch(() => {});
    await loiloPage.route('**/*', blockNonEssential).catch(() => {});

    const [classiSettled, loiloSettled] = await Promise.allSettled([
      fetchClassi(classiPage, creds, SMOKE_ONLY),
      fetchLoilo(loiloPage, context, creds, { smokeOnly: SMOKE_ONLY }),
    ]);

    let classi;
    let classiFatalErr = null;
    if (classiSettled.status === 'fulfilled') {
      classi = classiSettled.value;
    } else {
      classiFatalErr = classiSettled.reason;
      const errMsg = String(classiFatalErr && classiFatalErr.message ? classiFatalErr.message : classiFatalErr);
      console.error(`WARN: fetchClassi failed; continuing to Loilo (${errMsg})`);
      classi = {
        status: 'error',
        detail: `Navigation/fetch error: ${errMsg}`,
        final_url: classiPage.url(),
        title: '',
        logged_in: false,
        sections: {},
        group_posts: [],
      };
    }

    let loilo;
    let loiloFatalErr = null;
    if (loiloSettled.status === 'fulfilled') {
      loilo = loiloSettled.value;
    } else {
      loiloFatalErr = loiloSettled.reason;
      const errMsg = String(loiloFatalErr && loiloFatalErr.message ? loiloFatalErr.message : loiloFatalErr);
      console.error(`WARN: fetchLoilo failed (${errMsg})`);
      loilo = {
        status: 'error',
        detail: `Navigation/fetch error: ${errMsg}`,
        final_url: loiloPage.url(),
        title: '',
        logged_in: false,
        student_name: '',
        visited_courses: [],
        active_submissions: [],
        recent_timeline: [],
      };
    }

    // 成功時は両方完了後に 1 回だけ storageState を保存
    if ((classi && classi.logged_in) || (loilo && loilo.logged_in)) {
      await saveStorageStateSecure(context);
    }

    if (classiFatalErr && loiloFatalErr) {
      throw classiFatalErr;
    }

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

    const contentHash = computeContentHash(classi, loilo);

    const payload = {
      scraped_at: nowJstIso(),
      run_date: todayJstYmd(),
      content_hash: contentHash,
      smoke_only: SMOKE_ONLY,
      classi,
      loilo,
    };

    writeFileSecure(OUTPUT_JSON_FILE, JSON.stringify(payload, null, 2) + '\n');
    // school_raw.txt はオプトイン（WRITE_RAW_TXT=true のみ）
    if (process.env.WRITE_RAW_TXT === 'true') {
      writeFileSecure(OUTPUT_TXT_FILE, formatSchoolRawText(payload));
    }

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
        loilo_ocr: loilo.ocr_stats || null,
      })
    );
  } catch (err) {
    // No error screenshot: images are never written to disk by design.
    console.error(`fetch_school.js: 取得エラー (${err && err.message ? err.message : err})`);
    process.exitCode = 1;
  } finally {
    await context.close().catch(() => {});
    await browser.close().catch(() => {});
    if (relay) {
      await relay.close().catch(() => {});
    }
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
  loadSyncWindowPastDays,
  parseLoiLoActiveBoxes,
  parseLoiLoRecentSubmissionBoxes,
  detectLoiLoBoxSubmitted,
  isRecentTimelineEntry,
  parseTimelineDateMs,
  sortOcrCandidatesNewestFirst,
  maskOcrPii,
  escapeOcrBoundaryTags,
  formatOcrBlock,
  formatCardTextBlock,
  cleanCardText,
  parseZipEntriesInMemory,
  extractDirectDataFromLnfragmentJson,
  extractDirectTextFromLnfragmentBuffer,
  extractPdfTextFromBuffer,
  extractDirectCardContent,
  cleanOcrText,
  pruneOcrCache,
  loadOcrCache,
  saveOcrCache,
  fetchImageBufferWithRetry,
  fetchImageBufferInPage,
  collectOcrCandidateBuffer,
  processPendingOcrJobs,
  ocrImageBufferWithCache,
  createLocalOcrRecognizer,
  OVERSIZED_SENTINEL,
  matchApiEntryForCard,
  OCR_CACHE_SCHEMA_VERSION,
  OCR_MAX_TOTAL_BYTES,
  formatSchoolRawText,
  waitForPageCondition,
  navigateSettled,
  buildProxyConfig,
  buildLaunchOptions,
  buildBrowserLaunchOptions,
  sanitizeBrowserEnv,
  isClassiLoginUrl,
  isLoiLoLoginUrl,
  isClassiHost,
  isLoiloHost,
  shouldIgnoreHttpsErrors,
  startLocalProxyRelay,
  computeContentHash,
  fetchClassi,
  fetchLoilo,
};
