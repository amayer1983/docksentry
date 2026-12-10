// Runs the real app/static/app.js against a stand-in DOM and answers the
// "no channel left on" confirmation, to see what the form submit carries.
// `gjs scripts/js_confirm_probe.js app/static/app.js` prints JSON.
const GLib = imports.gi.GLib;
const [ok, bytes] = GLib.file_get_contents(ARGV[0]);
const src = new TextDecoder().decode(bytes);
var handlers = {};
var fakeForm = {dataset: {}, children: [], submitted: [], listeners: {},
  addEventListener(t, f) { this.listeners[t] = f; },
  appendChild(c) { this.children.push(c); },
  submit() { this.submitted.push(this.children.map(c => c.name + "=" + c.value)); }};
var generic = () => ({addEventListener() {}, classList: {add() {}, remove() {}, toggle() {}, contains() { return false; }}, style: {}, dataset: {}, setAttribute() {}, getAttribute() { return null; }, appendChild() {}, querySelector() { return null; }, querySelectorAll() { return []; }, focus() {}, textContent: ''});
var doc = {
  addEventListener(t, f) { (handlers[t] = handlers[t] || []).push(f); },
  getElementById(id) { return id === 'conn-form' ? fakeForm : generic(); },
  querySelectorAll(sel) { return sel.indexOf('channel_') >= 0 ? [{checked: false}] : []; },
  querySelector() { return null; },
  createElement(tag) { return {tag}; },
  body: {appendChild(){}, classList:{add(){},remove(){},toggle(){}}}, documentElement: {classList:{add(){},remove(){}}, setAttribute(){}, getAttribute(){return null}},
};
var win = {dsConfirm(msg, ok, opts) { ok(); }, addEventListener() {}, localStorage: {}};
try {
  var stubs = {URLSearchParams: function() { this.get = () => null; this.has = () => false; },
  location: {search: '', href: '', pathname: '/', hash: ''}, localStorage: {getItem() { return null; }, setItem() {}},
  sessionStorage: {getItem() { return null; }, setItem() {}}, fetch() { return new Promise(() => {}); },
  navigator: {}, setTimeout() {}, setInterval() {}, clearTimeout() {}, matchMedia() { return {matches: false, addEventListener() {}}; }};
  Object.assign(win, stubs); var names = ['document', 'window'].concat(Object.keys(stubs));
  new Function(...names, src)(doc, win, ...Object.keys(stubs).map(k => stubs[k]));
} catch (e) { print('LOAD ERROR ' + e); }
win.dsConfirm = function(msg, ok, opts) { ok(); };
(handlers['DOMContentLoaded'] || []).forEach(f => { try { f(); } catch (e) { print('DCL ERROR ' + e); } });
// Two submits with every channel off, answered "Save anyway": one with a
// named button pressed, one without (Enter / the plain Save button).
var out = [];
[{name: 'telegram_allowed_users_clear', value: '1'}, null].forEach(function(sub) {
  fakeForm.dataset = {}; fakeForm.children = []; fakeForm.submitted = [];
  var ev = {submitter: sub, preventDefault() { ev.prevented = true; }};
  fakeForm.listeners['submit'](ev);
  out.push({prevented: !!ev.prevented, submitted: fakeForm.submitted});
});
print(JSON.stringify(out));
