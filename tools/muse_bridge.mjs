import {readFile, writeFile} from 'node:fs/promises';
import {createHash} from 'node:crypto';
import {pathToFileURL} from 'node:url';

const SITE = 'https://muse.ai';
const CHAT = 'IC 视频生成';
const SPACE = 'IC Video Generation';
const COMPOSER = 'textarea[placeholder="消息"]';
const SETTINGS = 'button[aria-label="设置"]';
const THREAD_ROWS = 'nav[aria-label="旁聊"] [data-testid="hatch-thread-row"]';
const failure = message => ({ok: false, message});

function threadUrl(value) {
  const url = new URL(value, SITE);
  return url.origin === SITE && /^\/thread\/(?!new$)[\w-]+$/.test(url.pathname)
    ? SITE + url.pathname : null;
}

async function browserPage() {
  const spaces = await listTaskSpaces();
  const task = spaces.some(s => s.name === SPACE)
    ? await useTaskSpace(SPACE) : await createTaskSpace(SPACE);
  const page = task.page('p1');
  if (!/^https:\/\/muse\.ai(?:\/|$)/.test(await page.url())) await page.goto(SITE);
  return {task, page};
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
    return {ok: true, logged_in: false};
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
      const quota = settings.split("\n").map(line => line.match(
        /progressindicator "([^"]+)" \[value=(\d+), min=0, max=100\]/))
        .filter(Boolean);
      quotaDisplay = quota.map(([, label, value]) => `${label} ?? ${value}%`).join(' ? ') || null;
      if (label) {
        const masked = label.replace(/^(.).*(@.+)$/, '$1***$2');
        return {
          ok: true, logged_in: true, account_label: masked,
          account_id: createHash('sha256').update(label.toLowerCase()).digest('hex'),
          quota_display: quota.map(item => item.text.trim()).filter(Boolean).join(' · ') || null,
          quota_exhausted: quota.length > 0 && quota.every(([, , value]) => Number(value) === 100),
        };
      }
    }
    return {ok: true, logged_in: true, account_unverified: true, quota_display: quotaDisplay,
      message: stage};
  } catch {
    return {ok: true, logged_in: true, account_unverified: true, quota_display: quotaDisplay,
      message: stage};
  } finally {
    if (center) await center.close().catch(() => {});
    await page.click('[role="dialog"] button[aria-label="关闭"]').catch(() => {});
  }
}

async function openNamedThread(page) {
  const index = await page.evaluate(({rows, name}) => {
    const matching = [...document.querySelectorAll(rows)]
      .map((row, index) => ({row, index}))
      .filter(({row}) => row.querySelector('span[title]')?.getAttribute('title') === name);
    if (matching.length > 1) return -2;
    return matching[0]?.index ?? -1;
  }, {rows: THREAD_ROWS, name: CHAT});
  if (index === -2) throw new Error('找到多个同名旁聊，请先人工核对');
  if (index < 0) return false;
  await page.click(`${THREAD_ROWS} >> nth=${index}`);
  await page.waitForFunction(() => /^\/thread\/(?!new$)[\w-]+$/.test(location.pathname),
    undefined, {timeout: 10000});
  return true;
}

async function messages(page, job) {
  return page.evaluate(({marker, messageId}) => {
    const rows = [...document.querySelectorAll('[role=log] > [data-message-id]')];
    const matches = rows.filter(row => row.dataset.messageRole === 'user'
      && row.innerText.split('\n').some(line => line.trim() === marker)
      && (!messageId || row.dataset.messageId === messageId));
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
    }
    return {
      message_id: sent.dataset.messageId, attachments,
      text: replies.map(r => r.innerText).join('\n'),
      streaming: Boolean(document.querySelector('button[aria-label="停止"]')),
    };
  }, {marker: `Infinite-Canvas 任务 ID：${job.job_id}`, messageId: job.message_id});
}

async function prepare(page, job) {
  try {
    if (job.conversation) {
      const url = threadUrl(job.conversation);
      if (!url) throw new Error('?????????');
      if (await page.url() !== url) await page.goto(url);
    } else if (!(await openNamedThread(page))) {
      await page.click('button[aria-label="???"]');
      await page.waitForURL(`${SITE}/thread/new`, {timeout: 10000});
    }
    await page.waitForSelector(COMPOSER, {timeout: 10000});
    const busy = await page.evaluate(selector => {
      const composer = document.querySelector(selector);
      const root = composer?.closest('[data-hatch-composer-root]');
      return !root || Boolean(document.querySelector('button[aria-label="??"]')) || Boolean(composer.value)
        || Boolean(root.querySelector('button[aria-label*="??"], button[aria-label*="??"], button[aria-label*="Remove"]'))
        || Boolean(root.querySelector('input[type=file]')?.files.length);
    }, COMPOSER);
    if (busy || await messages(page, job)) return failure('??????????????');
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
    return {ok: true, draft_url: await page.url(), conversation: threadUrl(await page.url())};
  } catch {
    return failure('???????????');
  }
}

async function renameThread(page) {
  const row = `${THREAD_ROWS}[aria-current="page"]`;
  const rename = '[data-testid="hatch-thread-rename-input"]';
  const needRename = await page.evaluate(({selector, title}) => {
    const selected = document.querySelector(selector);
    const existing = selected?.querySelector('span[title]')?.getAttribute('title');
    if (!existing || existing === title) return false;
    const button = selected.querySelector('button[aria-label="??????"]');
    button?.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true}));
    return Boolean(button);
  }, {selector: row, title: CHAT});
  if (!needRename) return;
  await page.click('role:menuitem[name="???"]');
  await page.fill(rename, CHAT);
  await page.click('button[aria-label="??????????"]');
}

async function submit(page, job) {
  const prepared = await page.evaluate(({composer, prompt, url}) =>
    location.href === url && document.querySelector(composer)?.value === prompt
    && !document.querySelector('button[aria-label="??"]'),
  {composer: COMPOSER, prompt: job.structured_prompt, url: job.draft_url});
  if (!prepared || await messages(page, job)) {
    // A rejected guard may also mean the exact task marker is already visible.
    // In that case retain the verification lock and let poll reconcile it.
    const existing = await messages(page, job);
    return {...failure('??????????????????'),
      definitely_not_sent: !existing, conversation: threadUrl(await page.url())};
  }
  await page.press(COMPOSER, 'Enter');
  await page.waitForFunction(marker => [...document.querySelectorAll('[role=log] > [data-message-id]')]
    .some(row => row.dataset.messageRole === 'user' && row.innerText.split('\n').some(line => line.trim() === marker))
    && /^\/thread\/(?!new$)[\w-]+$/.test(location.pathname),
  `Infinite-Canvas ?? ID?${job.job_id}`, {timeout: 35000});
  const sent = await messages(page, job);
  const conversation = threadUrl(await page.url());
  if (sent && conversation) {
    await renameThread(page).catch(() => {});
    return {ok: true, conversation, message_id: sent.message_id};
  }
  return failure('????????');
}

async function findSent(page, job) {
  const expected = job.conversation ? threadUrl(job.conversation) : null;
  if (expected && await page.url() !== expected) await page.goto(expected);
  if (!expected && !threadUrl(await page.url())) await openNamedThread(page);
  await page.waitForSelector('[role="log"]', {timeout: 10000}).catch(() => {});
  let sent = await messages(page, job);
  if (!sent && !expected && await openNamedThread(page)) {
    await page.waitForSelector('[role="log"]', {timeout: 10000}).catch(() => {});
    sent = await messages(page, job);
  }
  const conversation = threadUrl(await page.url());
  return sent && conversation ? {...sent, conversation} : null;
}

async function real(request) {
  const {action, job, destination} = request;
  const {task, page} = await browserPage();
  const live = await account(task, page);
  if (action === 'status') return live;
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
    if (/正在生成|开始生成|generating (?:a|your|the) video/i.test(text)) {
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

async function mock({action, job, destination}) {
  if (action === 'status') {
    return {ok: true, logged_in: true, account_id: 'mock-account', account_label: 'Muse Mock', quota_display: 'mock'};
  }
  const sent = {ok: true, conversation: job.conversation || `${SITE}/thread/mock-video`,
    message_id: `mock-${job.job_id}`};
  if (action === 'prepare') return {ok: true, draft_url: `${SITE}/thread/new`};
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
    result = failure('Muse 浏览器步骤失败，请核对原会话');
  }
  console.log('IC_MUSE_RESULT ' + JSON.stringify(result));
}

const MOCK_MP4 = "AAAAIGZ0eXBpc29tAAACAGlzb21pc28yYXZjMW1wNDEAAAAIZnJlZQAAAs1tZGF0AAACrQYF//+p3EXpvebZSLeWLNgg2SPu73gyNjQgLSBjb3JlIDE2NSByMzIyMyAwNDgwY2IwIC0gSC4yNjQvTVBFRy00IEFWQyBjb2RlYyAtIENvcHlsZWZ0IDIwMDMtMjAyNSAtIGh0dHA6Ly93d3cudmlkZW9sYW4ub3JnL3gyNjQuaHRtbCAtIG9wdGlvbnM6IGNhYmFjPTEgcmVmPTMgZGVibG9jaz0xOjA6MCBhbmFseXNlPTB4MzoweDExMyBtZT1oZXggc3VibWU9NyBwc3k9MSBwc3lfcmQ9MS4wMDowLjAwIG1peGVkX3JlZj0xIG1lX3JhbmdlPTE2IGNocm9tYV9tZT0xIHRyZWxsaXM9MSA4eDhkY3Q9MSBjcW09MCBkZWFkem9uZT0yMSwxMSBmYXN0X3Bza2lwPTEgY2hyb21hX3FwX29mZnNldD0tMiB0aHJlYWRzPTEgbG9va2FoZWFkX3RocmVhZHM9MSBzbGljZWRfdGhyZWFkcz0wIG5yPTAgZGVjaW1hdGU9MSBpbnRlcmxhY2VkPTAgYmx1cmF5X2NvbXBhdD0wIGNvbnN0cmFpbmVkX2ludHJhPTAgYmZyYW1lcz0zIGJfcHlyYW1pZD0yIGJfYWRhcHQ9MSBiX2JpYXM9MCBkaXJlY3Q9MSB3ZWlnaHRiPTEgb3Blbl9nb3A9MCB3ZWlnaHRwPTIga2V5aW50PTI1MCBrZXlpbnRfbWluPTEgc2NlbmVjdXQ9NDAgaW50cmFfcmVmcmVzaD0wIHJjX2xvb2thaGVhZD00MCByYz1jcmYgbWJ0cmVlPTEgY3JmPTIzLjAgcWNvbXA9MC42MCBxcG1pbj0wIHFwbWF4PTY5IHFwc3RlcD00IGlwX3JhdGlvPTEuNDAgYXE9MToxLjAwAIAAAAAQZYiEABX//vfJ78Cm69vfgQAAAxVtb292AAAAbG12aGQAAAAAAAAAAAAAAAAAAAPoAAAD6AABAAABAAAAAAAAAAAAAAAAAQAAAAAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAACAAACP3RyYWsAAABcdGtoZAAAAAMAAAAAAAAAAAAAAAEAAAAAAAAD6AAAAAAAAAAAAAAAAAAAAAAAAQAAAAAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAEAAAAAAEAAAABAAAAAAACRlZHRzAAAAHGVsc3QAAAAAAAAAAQAAA+gAAAAAAAEAAAAAAbdtZGlhAAAAIG1kaGQAAAAAAAAAAAAAAAAAAEAAAABAAFXEAAAAAAAtaGRscgAAAAAAAAAAdmlkZQAAAAAAAAAAAAAAAFZpZGVvSGFuZGxlcgAAAAFibWluZgAAABR2bWhkAAAAAQAAAAAAAAAAAAAAJGRpbmYAAAAcZHJlZgAAAAAAAAABAAAADHVybCAAAAABAAABInN0YmwAAAC+c3RzZAAAAAAAAAABAAAArmF2YzEAAAAAAAAAAQAAAAAAAAAAAAAAAAAAAAAAEAAQAEgAAABIAAAAAAAAAAEVTGF2YzYyLjI4LjEwMSBsaWJ4MjY0AAAAAAAAAAAAAAAY//8AAAA0YXZjQwFkAAr/4QAXZ2QACqzZXsBEAAADAAQAAAMACDxIllgBAAZo6+PLIsD9+PgAAAAAEHBhc3AAAAABAAAAAQAAABRidHJ0AAAAAAAAFigAAAAAAAAAGHN0dHMAAAAAAAAAAQAAAAEAAEAAAAAAHHN0c2MAAAAAAAAAAQAAAAEAAAABAAAAAQAAABRzdHN6AAAAAAAAAsUAAAABAAAAFHN0Y28AAAAAAAAAAQAAADAAAABidWR0YQAAAFptZXRhAAAAAAAAACFoZGxyAAAAAAAAAABtZGlyYXBwbAAAAAAAAAAAAAAAAC1pbHN0AAAAJal0b28AAAAdZGF0YQAAAAEAAAAATGF2ZjYyLjEyLjEwMQ==";

if (typeof process !== 'undefined' && process.argv?.[2] === '--mock') {
  await run(pathToFileURL(process.argv[3]).href, true);
}
