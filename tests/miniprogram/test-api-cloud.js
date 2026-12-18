// 传输层双模测试 —— cloud 模式走 callContainer（path 直传不拼 BASE_URL），
// local 模式维持 wx.request+BASE_URL；未知 mode 回落 local；错误统一"后端不可达"。
// 与既有 test-*.js 同规格：node --test 直跑，setTransport/setMode 注入，不触网。
const test = require('node:test');
const assert = require('node:assert');
const api = require('../../miniprogram/utils/api.js');

function capture() {
  let captured;
  api.setTransport((opts) => {
    captured = opts;
    return Promise.resolve({ statusCode: 200, data: { ok: 1 } });
  });
  return () => captured;
}

test('cloud 模式传 path 不拼 BASE_URL', async () => {
  api.setMode('cloud');
  const get = capture();
  await api.request({ path: '/api/health' });
  assert.strictEqual(get().path, '/api/health');
  assert.strictEqual(get().url, undefined);
});

test('local 模式拼 BASE_URL', async () => {
  api.setMode('local');
  const get = capture();
  await api.request({ path: '/api/health' });
  // BASE_URL 是 config.js 单点配置（随部署环境换 IP），断言拼上当前配置值而非硬编码
  const { BASE_URL } = require('../../miniprogram/config.js');
  assert.ok(get().url.startsWith(BASE_URL + '/api/health'), `url=${get().url}`);
  assert.strictEqual(get().path, undefined);
});

test('未知 mode 回落 local', async () => {
  api.setMode('bogus');
  const get = capture();
  await api.request({ path: '/api/health' });
  assert.ok(get().url !== undefined);
});

test('statusCode>=400 统一后端不可达', async () => {
  api.setMode('cloud');
  api.setTransport(() => Promise.resolve({ statusCode: 502, data: {} }));
  await assert.rejects(api.request({ path: '/api/x' }), /后端不可达/);
});

test('retry=true 失败重发一次', async () => {
  api.setMode('cloud');
  let n = 0;
  api.setTransport(() => {
    n += 1;
    return n === 1 ? Promise.reject(new Error('net'))
                   : Promise.resolve({ statusCode: 200, data: {} });
  });
  await api.request({ path: '/api/x', retry: true });
  assert.strictEqual(n, 2);
});
