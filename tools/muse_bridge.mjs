import {readFile, writeFile} from 'node:fs/promises';
import {createHash} from 'node:crypto';
import {pathToFileURL} from 'node:url';

const SITE = 'https://muse.ai';
const CHAT = 'IC 视频生成';
const SPACE = 'IC Video Generation';
const THREAD_INIT = 'IC 视频生成：初始化专用视频生成旁聊。现在不需要生成视频，请仅回复“收到”即可。';
const STOP = 'button[aria-label="\u505c\u6b62"]';
const REMOVE_ATTACHMENT = 'button[aria-label*="\u79fb\u9664"], button[aria-label*="\u5220\u9664"], button[aria-label*="Remove"]';
const jobMarker = job => `Infinite-Canvas \u4efb\u52a1 ID\uff1a${job.job_id}`;
const COMPOSER = 'textarea[placeholder="消息"]';
const SETTINGS = 'button[aria-label="设置"]';
const THREAD_ROWS = 'nav[aria-label="旁聊"] [data-testid="hatch-thread-row"]';
const failure = message => ({ok: false, message});
const loggedOut = () => ({ok: true, logged_in: false, quota_display: null, quota_unknown: true});
const browserUnavailable = () => ({
  ok: false, error_code: 'browser_unavailable',
  message: '无法启动或连接 ego-lite 浏览器，请确认浏览器已安装并可启动',
});
const loginStatus = live => live.ok && !live.logged_in ? {
  ...live, needs_login: true, message: '已在 ego-lite 中打开 Muse 页面，请完成登录',
} : live;

function threadUrl(value) {
  if (typeof value !== 'string' || !value) return null;
  let url;
  try {
    url = new URL(value, SITE);
  } catch {
    return null;
  }
  return url.origin === SITE && /^\/thread\/(?!new$)[\w-]+$/.test(url.pathname)
    ? SITE + url.pathname : null;
}

async function browserPage() {
  let task, page;
  try {
    const spaces = await listTaskSpaces();
    task = spaces.some(s => s.name === SPACE)
      ? await useTaskSpace(SPACE) : await createTaskSpace(SPACE);
    page = task.page('p1');
  } catch {
    return browserUnavailable();
  }
  if (!/^https:\/\/muse\.ai(?:\/|$)/.test(await page.url())) await page.goto(SITE);
  return {task, page};
}

export function parseQuota(snapshot) {
  const readings = Array.from(snapshot.matchAll(
    /progressindicator "([^"]+)" \[value=(\d+(?:\.\d+)?), min=0, max=100\]/g));
  return {
    quota_display: readings.map(([, label, value]) => `${label} \u5df2\u7528 ${value}%`).join(' \u00b7 ') || null,
    quota_unknown: readings.length === 0,
    quota_exhausted: readings.length > 0 && readings.every(([, , value]) => Number(value) === 100),
  };
}

async function account(task, page) {
  try {
    await page.waitForSelector(SETTINGS, {timeout: 8000});
    const existingDialog = (await page.snapshot()).includes('dialog "设置"');
    if (!existingDialog) {
      await page.click(SETTINGS);
      await page.click('role:menuitem[name*="设置"]');
    }
    await page.waitForSelector('role:button[name="退出"]', {timeout: 5000});
  } catch {
    const snapshot = await page.snapshot();
    if (/\b(?:button|link)\b[^\r\n]*"(?:登录|登入|Log in|Sign in)(?:["\s]|$)/i.test(snapshot)) {
      return loggedOut();
    }
    return {ok: false, error_code: 'bridge_error', message: '无法识别 Muse 登录状态，请检查浏览器页面'};
  }

  let center;
  let quotaDisplay = null;
  let stage = "account_settings";
  try {
    stage = "account_center_popup";
    const opened = await page.click('role:button[name*="Meta 账户"]');
    if (opened.popups?.length === 1) {
      center = task.page(opened.popups[0].label);
      stage = "account_center_profile";
      await center.waitForFunction(() => location.origin === 'https://accountscenter.meta.com'
        && Boolean(document.querySelector('main a[href^="/account_overview"]')), undefined, {timeout: 16000});
      const label = await center.evaluate(() => {
        const links = [...document.querySelectorAll('main a[href^="/account_overview"]')];
        if (links.length !== 1) return null;
        return links[0].innerText.split('\n').map(s => s.trim())
          .find(s => /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(s)) || null;
      });
      const settings = await page.snapshot();
      const quota = parseQuota(settings);
      quotaDisplay = quota.quota_display;
      if (label) {
        const masked = label.replace(/^(.).*(@.+)$/, '$1***$2');
        return {
          ok: true, logged_in: true, account_label: masked,
          account_id: createHash('sha256').update(label.toLowerCase()).digest('hex'),
          ...quota,
        };
      }
    }
    return {ok: true, logged_in: true, account_unverified: true, quota_display: quotaDisplay, quota_unknown: quotaDisplay === null,
      message: stage};
  } catch {
    return {ok: true, logged_in: true, account_unverified: true, quota_display: quotaDisplay, quota_unknown: quotaDisplay === null,
      message: stage};
  } finally {
    if (center) await center.close().catch(() => {});
    await page.click('[role="dialog"] button[aria-label="关闭"]').catch(() => {});
  }
}

async function openNamedThread(page) {
  try {
    const index = await page.evaluate(({rows, name}) => {
      const sidebar = document.querySelector('nav[aria-label="旁聊"]');
      if (!sidebar || sidebar.closest('[aria-busy="true"]') || sidebar.querySelector('[aria-busy="true"]')) {
        return null;
      }
      const matching = [...document.querySelectorAll(rows)]
        .map((row, index) => ({row, index}))
        .filter(({row}) => row.querySelector('span[title]')?.getAttribute('title') === name);
      if (matching.length > 1) return null;
      return matching[0]?.index ?? -1;
    }, {rows: THREAD_ROWS, name: CHAT});
    if (index === -1) return 'missing';
    if (!Number.isInteger(index) || index < 0) return 'unknown';
    await page.click(`${THREAD_ROWS} >> nth=${index}`);
    await page.waitForFunction(({rows, name}) => /^\/thread\/(?!new$)[\w-]+$/.test(location.pathname)
      && document.querySelector(`${rows}[aria-current="page"] span[title]`)?.getAttribute('title') === name,
    {rows: THREAD_ROWS, name: CHAT}, {timeout: 10000});
    return threadUrl(await page.url()) ? 'opened' : 'unknown';
  } catch {
    return 'unknown';
  }
}

async function messages(page, job, conversation) {
  return page.evaluate(({marker, messageId, stop, path}) => {
    if (location.pathname !== path) return null;
    const rows = [...document.querySelectorAll('[role=log] > [data-message-id]')];
    const byMarker = rows.filter(row => row.dataset.messageRole === 'user'
      && row.innerText.split('\n').some(line => line.trim() === marker));
    const matches = byMarker.length > 1 && messageId
      ? byMarker.filter(row => row.dataset.messageId === messageId)
      : byMarker;
    if (matches.length !== 1) return null;
    const sent = matches[0];
    const replies = [];
    for (const row of rows.slice(rows.indexOf(sent) + 1)) {
      if (row.dataset.messageRole === 'user') break;
      if (row.dataset.messageRole === 'assistant') replies.push(row);
    }
    const attachments = [];
    for (const row of replies) {
      const links = [...row.querySelectorAll('a[href]')];
      for (const [index, link] of links.entries()) {
        const filename = [link.getAttribute('download'), link.innerText, link.getAttribute('aria-label'),
          new URL(link.href, location.href).pathname.split('/').at(-1)]
          .find(value => value && /\.mp4$/i.test(value.trim()));
        if (filename && /^https?:/.test(link.href)) {
          const address = new URL(link.href);
          attachments.push({message_id: row.dataset.messageId, index, name: filename.trim(),
            resource: address.origin + address.pathname});
        }
      }
      for (const [index, video] of [...row.querySelectorAll('video')].entries()) {
        const url = video.currentSrc || video.src;
        if (/^(https:|blob:)/.test(url)) {
          const address = new URL(url);
          const resource = address.origin + address.pathname;
          if (!attachments.some(item => item.resource === resource)) {
            attachments.push({message_id: row.dataset.messageId, index, video: true, resource});
          }
        }
      }
      if (!attachments.some(item => item.message_id === row.dataset.messageId)
          && /视频时长|video duration/i.test(row.innerText || '')) {
        const imgs = [...row.querySelectorAll('img')];
        if (imgs.length > 0) {
          attachments.push({
            message_id: row.dataset.messageId,
            index: 0,
            card: true,
            resource: `card:${row.dataset.messageId}:0`,
          });
        }
      }
    }
    return {
      message_id: sent.dataset.messageId, attachments,
      text: replies.map(r => r.innerText).join('\n'),
      streaming: Boolean(document.querySelector(stop)),
    };
  }, {marker: jobMarker(job), messageId: job.message_id, stop: STOP, path: new URL(conversation).pathname});
}

async function createDedicatedThread(page) {
  const draft = SITE + '/thread/new';
  try {
    await page.goto(draft);
    await page.waitForSelector(COMPOSER, {timeout: 10000});
    if (await page.url() !== draft) return null;
    await page.fill(COMPOSER, THREAD_INIT);
    await page.press(COMPOSER, 'Enter');
    await page.waitForFunction(() => /^\/thread\/(?!new$)[\w-]+$/.test(location.pathname),
      undefined, {timeout: 25000});
    const conversation = threadUrl(await page.url());
    if (!conversation) return null;
    await page.waitForFunction(({selector, stop, path, initText}) => {
      const composer = document.querySelector(selector);
      if (location.pathname !== path || !composer?.getClientRects().length
          || composer.matches(':disabled,[readonly],[aria-disabled="true"]') || document.querySelector(stop)) {
        return false;
      }
      const rows = [...document.querySelectorAll('[role=log] > [data-message-id]')];
      const normalize = text => (text || '').replace(/\s+/g, ' ').trim();
      const init = rows.findIndex(row => row.dataset.messageRole === 'user'
        && normalize(row.innerText).includes(normalize(initText)));
      if (init < 0) return false;
      const replies = rows.slice(init + 1);
      const nextUser = replies.findIndex(row => row.dataset.messageRole === 'user');
      return replies.slice(0, nextUser < 0 ? replies.length : nextUser).some(row =>
        row.dataset.messageRole === 'assistant' && (row.innerText || '').trim().length > 0);
    }, {selector: COMPOSER, stop: STOP, path: new URL(conversation).pathname, initText: THREAD_INIT},
    {timeout: 25000});
    return threadUrl(await page.url()) === conversation ? conversation : null;
  } catch {
    return null;
  }
}

function threadPageState({selector, path}) {
  if (location.origin !== 'https://muse.ai' || !document.body
      || /\/(?:login|signin|auth)(?:\/|$)/i.test(location.pathname)) return false;
  const loginPrompt = [...document.querySelectorAll('button, a, [role="button"]')].some(control =>
    control.getClientRects().length && /^(?:登录|登入|登录或注册|log in|sign in)$/i.test(control.textContent.trim()));
  if (loginPrompt) return false;
  if (location.pathname !== path && /^\/thread\/(?!new$)[\w-]+$/.test(location.pathname)) return false;
  const notices = document.body.cloneNode(true);
  notices.querySelectorAll('[role="log"], nav, aside, script, style, template, [hidden], [aria-hidden="true"]')
    .forEach(node => node.remove());
  if (/找不到对话|对话不存在|对话已删除|此对话已归档|已删除|已归档|conversation not found|thread not found|(?:thread|conversation) (?:is|was|has been) (?:archived|deleted)/i.test(notices.textContent)) {
    return 'missing';
  }
  const composer = document.querySelector(selector);
  return location.pathname === path && composer?.getClientRects().length
    && !composer.matches(':disabled,[readonly],[aria-disabled="true"]') ? 'accessible' : false;
}

async function isThreadAccessible(page, expectedUrl) {
  try {
    if (threadUrl(await page.url()) !== expectedUrl) await page.goto(expectedUrl);
    const args = {selector: COMPOSER, path: new URL(expectedUrl).pathname};
    await page.waitForFunction(threadPageState, args, {timeout: 6000});
    const state = await page.evaluate(threadPageState, args);
    if (state === 'missing') return 'missing';
    if (state === 'accessible' && threadUrl(await page.url()) === expectedUrl) return 'accessible';
  } catch {
    return 'unknown';
  }
  return 'unknown';
}

export async function prepare(page, job) {
  try {
    const expected = threadUrl(job.conversation);
    const unknownThread = () => failure('无法确认原 Muse 旁聊状态，请稍后重试或核对浏览器');
    let recreated = false;
    let conversation = null;
    if (job.conversation) {
      const state = expected ? await isThreadAccessible(page, expected) : 'unknown';
      if (state === 'unknown') return unknownThread();
      if (state === 'accessible') conversation = expected;
    }
    if (!conversation) {
      const named = await openNamedThread(page);
      if (named === 'unknown') return failure('无法打开或确认已有专用 Muse 旁聊，请稍后重试');
      if (named === 'opened') {
        const candidate = threadUrl(await page.url());
        if (!candidate || await isThreadAccessible(page, candidate) !== 'accessible') return unknownThread();
        conversation = candidate;
      } else {
        conversation = await createDedicatedThread(page);
      }
      recreated = true;
    }
    if (!conversation) return failure('无法自动创建专用 Muse 旁聊，请检查浏览器状态');
    await page.waitForSelector(COMPOSER, {timeout: 10000});
    const busy = await page.evaluate(({selector, stop, remove}) => {
      const composer = document.querySelector(selector);
      const root = composer?.closest('[data-hatch-composer-root]');
      return !root || Boolean(document.querySelector(stop)) || Boolean(composer.value)
        || Boolean(root.querySelector(remove)) || Boolean(root.querySelector('input[type=file]')?.files.length);
    }, {selector: COMPOSER, stop: STOP, remove: REMOVE_ATTACHMENT});
    if (busy || await messages(page, job, conversation)) return failure('Muse 旁聊正忙或已有草稿');
    if (job.images.length) {
      const paths = job.images.map(image => image.path);
      await page.setInputFiles('[data-hatch-composer-root] input[type=file]', paths);
      await page.waitForFunction(names => {
        const root = document.querySelector('[data-hatch-composer-root]');
        return root && names.every(name => root.innerText.includes(name)
          || [...root.querySelectorAll('[title],[aria-label],[alt]')].some(e =>
            [e.title, e.getAttribute('aria-label'), e.getAttribute('alt')].some(label => label?.includes(name))));
      }, job.images.map(image => image.name), {timeout: 25000});
    }
    await page.fill(COMPOSER, job.structured_prompt);
    return {ok: true, conversation, conversation_recreated: recreated};
  } catch {
    return failure('无法准备 Muse 旁聊或参考图');
  }
}

export async function submit(page, job) {
  const expected = job.conversation && threadUrl(job.conversation);
  if (!expected || threadUrl(await page.url()) !== expected) {
    return {...failure('已准备的 Muse 旁聊发生变化'), definitely_not_sent: true};
  }
  const prepared = await page.evaluate(({composer, prompt, stop}) =>
    document.querySelector(composer)?.value === prompt && !document.querySelector(stop),
  {composer: COMPOSER, prompt: job.structured_prompt, stop: STOP});
  const existing = await messages(page, job, expected);
  if (!prepared || existing) {
    return {...failure('草稿已变化或原旁聊已有此任务'),
      definitely_not_sent: !existing};
  }
  await page.press(COMPOSER, 'Enter');
  await page.waitForFunction(({marker, expectedPath}) =>
    location.pathname === expectedPath && [...document.querySelectorAll('[role=log] > [data-message-id]')]
      .some(row => row.dataset.messageRole === 'user'
        && row.innerText.split('\n').some(line => line.trim() === marker)),
  {marker: jobMarker(job), expectedPath: new URL(expected).pathname}, {timeout: 35000});
  const sent = await messages(page, job, expected);
  if (sent && threadUrl(await page.url()) === expected) {
    return {ok: true, conversation: expected, message_id: sent.message_id};
  }
  return failure('无法核对 Muse 的发送结果');
}

export async function findSent(page, job) {
  const expected = threadUrl(job.conversation);
  if (!expected) return null;
  if (threadUrl(await page.url()) !== expected) await page.goto(expected);
  await page.waitForSelector('[role="log"]', {timeout: 10000}).catch(() => {});
  const conversation = threadUrl(await page.url());
  if (conversation !== expected) return null;
  const sent = await messages(page, job, conversation);
  return sent ? {...sent, conversation} : null;
}

async function real(request) {
  const {action, job, destination} = request;
  const browser = await browserPage();
  if (!browser.page) return browser;
  const {task, page} = browser;
  const live = await account(task, page);
  if (action === 'status') return live;
  if (action === 'open_login') return loginStatus(live);
  if (!live.ok) return {...live, definitely_not_sent: action === 'submit'};
  if (!live.logged_in || !live.account_id || live.account_id !== job.account_id) {
    return {...failure('请登录并核对已绑定的 Muse 账号'), definitely_not_sent: action === 'submit'};
  }
  if (action === 'prepare') return prepare(page, job);
  if (action === 'submit') {
    if (live.quota_exhausted) return {...failure('Muse 显示额度不足'), definitely_not_sent: true};
    return submit(page, job);
  }
  const sent = await findSent(page, job);
  if (!sent) return failure('原旁聊中未找到该任务的发送记录');
  const {conversation, message_id, attachments, text, streaming} = sent;
  if (action === 'poll') {
    const result = {ok: true, conversation, message_id};
    if (streaming) return {...result, status: 'waiting_reply'};
    if (attachments.length === 1) return {...result, status: 'downloading', attachment: attachments[0]};
    if (attachments.length > 1) {
      return {...result, status: 'needs_action', message: '发现多个 MP4，请在原会话核对并导入'};
    }
    if (streaming) return {...result, status: 'waiting_reply'};
    if (/正在生成|开始生成|已提交生成|已提交.*视频|成片出来后|generating (?:a|your|the) video/i.test(text)) {
      return {...result, status: 'generating'};
    }
    if (text) return {...result, status: 'needs_action', message: 'Muse 已回复，请核对原会话'};
    return {...result, status: 'waiting_reply'};
  }
  if (action === 'download') {
    const attachment = attachments.find(item => Object.keys(job.attachment).every(
      key => item[key] === job.attachment[key]));
    if (!attachment || attachments.length !== 1) return failure('原附件无法唯一识别');
    const row = `[role="log"] > [data-message-id=${JSON.stringify(attachment.message_id)}]`;
    const selector = `${row} ${attachment.video ? 'video' : 'a[href]'} >> nth=${attachment.index}`;
    if (attachment.card) {
      const {readdir, stat, copyFile} = await import('node:fs/promises');
      const {homedir} = await import('node:os');
      const {join} = await import('node:path');
      const dlDir = join(homedir(), 'Downloads');
      const beforeFiles = new Set((await readdir(dlDir).catch(() => [])).filter(f => /\.mp4$/i.test(f)));
      const startedAt = Date.now() - 2000;
      await page.evaluate((id) => {
        const row = [...document.querySelectorAll('[role=log] > [data-message-id]')]
          .find(e => e.dataset.messageId === id);
        if (row) row.scrollIntoView();
      }, attachment.message_id);
      await new Promise(r => setTimeout(r, 800));
      await page.click(`[role="log"] > [data-message-id=${JSON.stringify(attachment.message_id)}] button[aria-label="更多选项"]`);
      await new Promise(r => setTimeout(r, 600));
      const clickedSave = await page.evaluate(() => {
        const item = [...document.querySelectorAll('[role="menuitem"], [role="menu"] button, [role="dialog"] button')]
          .find(e => /^(保存|Save|下载|Download)$/i.test((e.innerText || '').trim()));
        if (item) { item.click(); return true; }
        return false;
      });
      if (!clickedSave) return failure('未找到视频保存按钮');
      const deadline = Date.now() + 45000;
      let savedFile = null;
      while (Date.now() < deadline) {
        const entries = await readdir(dlDir).catch(() => []);
        const candidates = [];
        for (const name of entries) {
          if (!/\.mp4$/i.test(name) || beforeFiles.has(name)) continue;
          const full = join(dlDir, name);
          const info = await stat(full).catch(() => null);
          if (info && info.isFile() && info.size > 0 && info.mtimeMs >= startedAt) {
            candidates.push({full, mtimeMs: info.mtimeMs, matchId: name.includes(job.job_id.slice(0, 12))});
          }
        }
        candidates.sort((a, b) => Number(b.matchId) - Number(a.matchId) || b.mtimeMs - a.mtimeMs);
        if (candidates.length > 0 && !entries.some(f => f.endsWith('.crdownload'))) {
          savedFile = candidates[0].full;
          break;
        }
        await new Promise(r => setTimeout(r, 1000));
      }
      if (!savedFile) return failure('视频保存超时，未在下载目录找到 MP4');
      await copyFile(savedFile, destination);
      return {ok: true};
    }
    if (attachment.video) {
      const url = await page.evaluate(({id, index}) => {
        const row = [...document.querySelectorAll('[role=log] > [data-message-id]')]
          .find(e => e.dataset.messageId === id);
        const video = row?.querySelectorAll('video')[index];
        return video?.currentSrc || video?.src;
      }, {id: attachment.message_id, index: attachment.index});
      const result = await page.fetch(url, {saveAs: destination, timeout: 50000});
      return result.ok ? {ok: true} : failure('视频附件无法下载');
    }
    const completed = page.waitForEvent('download', {timeout: 45000});
    const [, download] = await Promise.all([page.click(selector), completed]);
    await download.saveAs(destination);
    return {ok: true};
  }
  return failure('Unknown Muse action');
}

async function mock({action, job, destination, logged_in}) {
  if (action === 'status' || action === 'open_login') {
    const loggedIn = logged_in ?? (process.env.MUSE_BRIDGE_MOCK_LOGGED_IN !== '0');
    const live = loggedIn
      ? {ok: true, logged_in: true, account_id: 'mock-account', account_label: 'Muse Mock', quota_display: 'mock'}
      : loggedOut();
    return action === 'open_login' ? loginStatus(live) : live;
  }
  const sent = {ok: true, conversation: job.conversation || `${SITE}/thread/mock-video`,
    message_id: `mock-${job.job_id}`};
  if (action === 'prepare') {
    const recreated = !job.conversation || /deleted|archived/i.test(job.conversation);
    return {ok: true, conversation: recreated ? `${SITE}/thread/mock-recreated` : sent.conversation,
      conversation_recreated: recreated};
  }
  if (action === 'submit') return sent;
  if (action === 'poll') return {...sent, status: 'downloading', attachment: {name: 'mock.mp4'}};
  if (action === 'download') {
    // One black 16×16 H.264 frame in a valid MP4 container.
    await writeFile(destination, Buffer.from(MOCK_MP4, 'base64'));
    return {ok: true};
  }
  return failure('Unknown Muse action');
}

export async function run(requestPath, useMock = false) {
  let result;
  try {
    const request = JSON.parse(await readFile(new URL(requestPath), 'utf8'));
    result = await (useMock ? mock(request) : real(request));
  } catch {
    result = {...failure('Muse 浏览器步骤失败，请核对原会话'), error_code: 'bridge_error'};
  }
  console.log('IC_MUSE_RESULT ' + JSON.stringify(result));
}

const MOCK_MP4 = "AAAAIGZ0eXBpc29tAAACAGlzb21pc28yYXZjMW1wNDEAAAAIZnJlZQAAAs1tZGF0AAACrQYF//+p3EXpvebZSLeWLNgg2SPu73gyNjQgLSBjb3JlIDE2NSByMzIyMyAwNDgwY2IwIC0gSC4yNjQvTVBFRy00IEFWQyBjb2RlYyAtIENvcHlsZWZ0IDIwMDMtMjAyNSAtIGh0dHA6Ly93d3cudmlkZW9sYW4ub3JnL3gyNjQuaHRtbCAtIG9wdGlvbnM6IGNhYmFjPTEgcmVmPTMgZGVibG9jaz0xOjA6MCBhbmFseXNlPTB4MzoweDExMyBtZT1oZXggc3VibWU9NyBwc3k9MSBwc3lfcmQ9MS4wMDowLjAwIG1peGVkX3JlZj0xIG1lX3JhbmdlPTE2IGNocm9tYV9tZT0xIHRyZWxsaXM9MSA4eDhkY3Q9MSBjcW09MCBkZWFkem9uZT0yMSwxMSBmYXN0X3Bza2lwPTEgY2hyb21hX3FwX29mZnNldD0tMiB0aHJlYWRzPTEgbG9va2FoZWFkX3RocmVhZHM9MSBzbGljZWRfdGhyZWFkcz0wIG5yPTAgZGVjaW1hdGU9MSBpbnRlcmxhY2VkPTAgYmx1cmF5X2NvbXBhdD0wIGNvbnN0cmFpbmVkX2ludHJhPTAgYmZyYW1lcz0zIGJfcHlyYW1pZD0yIGJfYWRhcHQ9MSBiX2JpYXM9MCBkaXJlY3Q9MSB3ZWlnaHRiPTEgb3Blbl9nb3A9MCB3ZWlnaHRwPTIga2V5aW50PTI1MCBrZXlpbnRfbWluPTEgc2NlbmVjdXQ9NDAgaW50cmFfcmVmcmVzaD0wIHJjX2xvb2thaGVhZD00MCByYz1jcmYgbWJ0cmVlPTEgY3JmPTIzLjAgcWNvbXA9MC42MCBxcG1pbj0wIHFwbWF4PTY5IHFwc3RlcD00IGlwX3JhdGlvPTEuNDAgYXE9MToxLjAwAIAAAAAQZYiEABX//vfJ78Cm69vfgQAAAxVtb292AAAAbG12aGQAAAAAAAAAAAAAAAAAAAPoAAAD6AABAAABAAAAAAAAAAAAAAAAAQAAAAAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAACAAACP3RyYWsAAABcdGtoZAAAAAMAAAAAAAAAAAAAAAEAAAAAAAAD6AAAAAAAAAAAAAAAAAAAAAAAAQAAAAAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAEAAAAAAEAAAABAAAAAAACRlZHRzAAAAHGVsc3QAAAAAAAAAAQAAA+gAAAAAAAEAAAAAAbdtZGlhAAAAIG1kaGQAAAAAAAAAAAAAAAAAAEAAAABAAFXEAAAAAAAtaGRscgAAAAAAAAAAdmlkZQAAAAAAAAAAAAAAAFZpZGVvSGFuZGxlcgAAAAFibWluZgAAABR2bWhkAAAAAQAAAAAAAAAAAAAAJGRpbmYAAAAcZHJlZgAAAAAAAAABAAAADHVybCAAAAABAAABInN0YmwAAAC+c3RzZAAAAAAAAAABAAAArmF2YzEAAAAAAAAAAQAAAAAAAAAAAAAAAAAAAAAAEAAQAEgAAABIAAAAAAAAAAEVTGF2YzYyLjI4LjEwMSBsaWJ4MjY0AAAAAAAAAAAAAAAY//8AAAA0YXZjQwFkAAr/4QAXZ2QACqzZXsBEAAADAAQAAAMACDxIllgBAAZo6+PLIsD9+PgAAAAAEHBhc3AAAAABAAAAAQAAABRidHJ0AAAAAAAAFigAAAAAAAAAGHN0dHMAAAAAAAAAAQAAAAEAAEAAAAAAHHN0c2MAAAAAAAAAAQAAAAEAAAABAAAAAQAAABRzdHN6AAAAAAAAAsUAAAABAAAAFHN0Y28AAAAAAAAAAQAAADAAAABidWR0YQAAAFptZXRhAAAAAAAAACFoZGxyAAAAAAAAAABtZGlyYXBwbAAAAAAAAAAAAAAAAC1pbHN0AAAAJal0b28AAAAdZGF0YQAAAAEAAAAATGF2ZjYyLjEyLjEwMQ==";

if (typeof process !== 'undefined' && process.argv?.[2] === '--mock') {
  await run(pathToFileURL(process.argv[3]).href, true);
}
