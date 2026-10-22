const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const html = fs.readFileSync(path.join(__dirname, '..', 'panel_page.html'), 'utf8');
const code = html.slice(html.indexOf('function apiHeaders('), html.indexOf('// ★ / 和 /m'));

async function check(user, response, expected) {
  const messages = [];
  const sandbox = {
    PW: '', TOK: '',
    document: {getElementById: id => ({value: id === 'user' ? user : 'FAKE'})},
    toast: message => messages.push(message),
    logout: message => messages.push(message),
    fetch: () => response instanceof Error ? Promise.reject(response) : Promise.resolve(response),
    _setLS() {}, startUI() {}, openChpass() {},
  };
  vm.createContext(sandbox);
  vm.runInContext(code, sandbox);
  sandbox.login();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(messages.at(-1), expected);
}

(async () => {
  for (const user of ['', 'merchant']) {
    await check(user, {status: 401, json: async () => ({ok: false,
      error: '此 IP 登录失败，已暂时锁定，请 299 秒后再试'})},
      '此 IP 登录失败，已暂时锁定，请 299 秒后再试');
    await check(user, new TypeError('Failed to fetch'), '连接失败，请检查网络后重试');
  }
  console.log('Admin and merchant login: lock reason and network errors remain distinct.');
})().catch(error => { console.error(error); process.exitCode = 1; });
