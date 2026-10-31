const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const html = fs.readFileSync(path.join(__dirname, '..', 'panel_page.html'), 'utf8');
const calls = [], notices = [];
const elements = {extDays: {value: ''}, extModal: {style: {}}};
const sandbox = {
  document: {getElementById(id) { return elements[id]; }},
  api(url, options) { calls.push([url, JSON.parse(options.body)]); return Promise.resolve({ok: true}); },
  toast(text) { notices.push(text); }, refresh() {},
};
vm.createContext(sandbox);
vm.runInContext(html.slice(html.indexOf('var extId = null;'), html.indexOf('function refresh(){')), sandbox);
for (const value of ['', '0', '-2', '1.5', '36501']) {
  sandbox.extId = 'example';
  elements.extDays.value = value;
  sandbox.doCustomExtend();
}
assert.equal(calls.length, 0);
sandbox.extId = 'example';
elements.extDays.value = '15';
sandbox.doCustomExtend();
assert.deepEqual(calls.pop(), ['/api/bots/example/extend', {duration: 'custom', days: 15}]);
assert.equal(elements.extModal.style.display, 'none');
sandbox.extId = 'example';
sandbox.doExtend('30d', '1个月');
assert.deepEqual(calls.pop(), ['/api/bots/example/extend', {duration: '30d'}]);
console.log('Custom renewal: invalid days blocked, valid days submitted, fixed plans preserved.');
