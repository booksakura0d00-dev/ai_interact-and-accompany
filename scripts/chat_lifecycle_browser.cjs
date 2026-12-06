const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_CORE_MODULE || 'playwright-core');

const origin = 'http://127.0.0.1:5173/';
const base = 'http://127.0.0.1:8000';
const chatUrl = base + '/api/v1/chat';
const pendingKey = 'elder-assistant-pending-chat';
const isChat = request => request.method() === 'POST' && request.url() === chatUrl;
const state = async () => (await fetch(base + '/__browser_test/state')).json();

async function until(check) {
  for (let attempt = 0; attempt < 100; attempt++) {
    if (await check()) return;
    await new Promise(resolve => setTimeout(resolve, 30));
  }
  throw new Error('Browser fixture did not reach the expected state');
}

async function open(browser, abortFirst = false) {
  const context = await browser.newContext();
  await context.route('**/*', route => new URL(route.request().url()).hostname === '127.0.0.1'
    ? route.continue() : route.abort());
  const page = await context.newPage();
  if (abortFirst) await page.addInitScript(() => {
    const timeout = AbortSignal.timeout.bind(AbortSignal);
    const wasAborted = sessionStorage.getItem('test-shortened-first-chat');
    AbortSignal.timeout = ms => {
      if (ms === 2800 && !wasAborted) {
        sessionStorage.setItem('test-shortened-first-chat', 'yes');
        return timeout(160);
      }
      return timeout(ms);
    };
  });
  const requests = [];
  const errors = [];
  page.on('request', request => {
    if (isChat(request)) requests.push(request);
  });
  page.on('pageerror', error => errors.push(error.name));
  await page.goto(origin);
  await page.locator('#modePillText').filter({hasText:'联机 · 模拟模型'}).waitFor();
  await page.getByRole('button', {name:'帮我查一查'}).click();
  return {context, page, requests, errors};
}

async function submit(page, button = '#sendBtn') {
  const response = page.waitForResponse(r => isChat(r.request()));
  await page.locator(button).click();
  return response;
}

function key(request) {
  return request.headers()['idempotency-key'];
}

async function main() {
  const browser = await chromium.launch({
    executablePath: process.env.CHROMIUM_EXECUTABLE
      || 'C:/Program Files/Google/Chrome/Application/chrome.exe',
  });
  try {
    const timeout = await open(browser);
    await timeout.page.locator('#input').fill('timeout');
    const failed = await submit(timeout.page);
    assert.equal(failed.status(), 504);
    assert.equal((await failed.json()).error.code, 'CHAT_ANSWER_TIMEOUT');
    await timeout.page.getByText('原请求的结果尚未确认。',{exact:false}).waitFor();
    assert.equal(await timeout.page.locator('#input').inputValue(),'timeout');
    assert(await timeout.page.locator('#sendBtn').isEnabled());
    const replayFailure = await submit(timeout.page);
    assert.equal(replayFailure.status(), 409);
    assert.equal((await replayFailure.json()).error.code, 'IDEMPOTENCY_UNCERTAIN');
    assert.equal(key(timeout.requests[0]), key(timeout.requests[1]));
    assert.equal((await state()).calls.timeout, 1);
    const explicit = await submit(timeout.page,'#restartRequest');
    assert.equal(explicit.status(), 200);
    assert.notEqual(key(timeout.requests[2]), key(timeout.requests[0]));
    await until(async () => (await state()).calls.timeout === 2);
    assert((await state()).cancelled === 1);
    assert.deepEqual(timeout.errors,[]);
    console.log('PASS backend 504 first, preserved draft and key, uncertain replay, explicit new generation');
    await timeout.context.close();

    const aborted = await open(browser,true);
    await aborted.page.locator('#input').fill('held');
    await aborted.page.locator('#sendBtn').click();
    await aborted.page.getByText('请求超时，请稍后再试。',{exact:false}).waitFor();
    assert(await aborted.page.locator('#sendBtn').isEnabled());
    assert.equal((await state()).calls.held, 1);
    assert.equal((await state()).busy, 1);
    const original = key(aborted.requests[0]);
    assert(original);
    await aborted.page.reload();
    await aborted.page.locator('#modeTag').filter({hasText:'联机 · 模拟模型'}).waitFor();
    assert.equal(await aborted.page.locator('#input').inputValue(),'held');
    assert.equal((await aborted.page.evaluate(name => JSON.parse(sessionStorage.getItem(name)), pendingKey)).key,original);
    assert.equal(aborted.requests.length,1);
    const progress = await submit(aborted.page);
    assert.equal(progress.status(),409);
    assert.equal((await progress.json()).error.code,'IDEMPOTENCY_IN_PROGRESS');
    assert.equal(key(aborted.requests[1]),original);
    assert.equal((await state()).calls.held,1);
    await fetch(base+'/__browser_test/release',{method:'POST'});
    await until(async () => (await state()).busy===0);
    const cached = await submit(aborted.page);
    assert.equal(cached.status(),200);
    assert.equal(key(aborted.requests[2]),original);
    assert.equal((await cached.json()).turn,1);
    await aborted.page.locator('.row.bot .source').last().waitFor();
    assert.equal((await state()).calls.held,1);
    assert.equal(await aborted.page.evaluate(name => sessionStorage.getItem(name), pendingKey),null);
    assert.deepEqual(aborted.errors,[]);
    console.log('PASS browser abort, reload without automatic POST, same-key 409, cached answer displayed once');
    await aborted.context.close();

    const double = await open(browser);
    await double.page.locator('#input').fill('click');
    const answer = double.page.waitForResponse(r=>isChat(r.request()));
    await double.page.evaluate(() => {
      const send = document.querySelector('#sendBtn');
      send.click();
      send.click();
    });
    const first = await answer;
    assert.equal(first.status(),200);
    assert.equal(double.requests.length,1);
    const originalResponse = await first.json();
    const request = double.requests[0];
    const duplicate = await fetch(chatUrl,{
      method:'POST', headers:{'Content-Type':'application/json','Idempotency-Key':key(request)},
      body:request.postData(),
    });
    assert.equal(duplicate.status,200);
    assert.deepEqual(await duplicate.json(),originalResponse);
    assert.equal((await state()).calls.click,1);
    assert.deepEqual(double.errors,[]);
    console.log('PASS double click sends one POST, completed replay matches full response with one generation');
    await double.context.close();
    const expired = await open(browser);
    await expired.page.evaluate(name => sessionStorage.setItem(name, JSON.stringify({
      key:'expired-old-key', text:'手机字体怎么调大？', sessionId:null,
      apiBase:'http://127.0.0.1:8000', expiresAt:Date.now()-1000,
    })), pendingKey);
    await expired.page.reload();
    await expired.page.locator('#modeTag').filter({hasText:'联机 · 模拟模型'}).waitFor();
    await expired.page.locator('#sendBtn').click();
    await expired.page.getByText('已超过保留期限',{exact:false}).waitFor();
    assert.equal(expired.requests.length,0);
    const newAttempt = await submit(expired.page,'#restartRequest');
    assert.equal(newAttempt.status(),200);
    assert.notEqual(key(expired.requests[0]),'expired-old-key');
    assert.deepEqual(expired.errors,[]);
    console.log('PASS expired restored draft prompts explicit reissue without silently replaying old key');
    await expired.context.close();
    console.log('Chromium', browser.version());
  } finally {
    await browser.close();
  }
}

main().catch(error => {console.error(error); process.exitCode=1;});
