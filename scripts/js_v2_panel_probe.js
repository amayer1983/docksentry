// Runs the real app/static/v2.js against a stand-in DOM and a given
// /api/v2/status document, opens the detail panel of one row with the
// click the page would get, and prints the HTML it puts into the panel.
// `gjs scripts/js_v2_panel_probe.js app/static/v2.js status.json <key>`
const GLib = imports.gi.GLib;
const read = p => new TextDecoder().decode(GLib.file_get_contents(p)[1]);
const src = read(ARGV[0]);
const data = JSON.parse(read(ARGV[1]));
var els = {};
var element = () => ({innerHTML: '', textContent: '', hidden: false,
  options: [], dataset: {}, style: {}, value: '', disabled: false,
  classList: {add() {}, remove() {}, toggle() {}, contains() { return false; }},
  addEventListener() {}, appendChild() {}, setAttribute() {},
  querySelectorAll() { return []; }, querySelector() { return null; }});
var handlers = {};
var sheet = element();
var doc = {
  readyState: 'complete',
  addEventListener(type, fn) { handlers[type] = fn; },
  getElementById(id) { return els[id] = els[id] || element(); },
  querySelectorAll() { return []; },
  querySelector(sel) { return /v2-panel-sheet/.test(sel) ? sheet : null; },
  createElement() { return element(); },
  body: {appendChild() {}},
};
// A promise that is already settled, so no event loop is needed.
var settled = v => ({then(f) { return settled(f(v)); }, catch() { return this; }});
var stubs = {
  location: {search: '', href: '', pathname: '/'},
  fetch() { return settled({status: 200, json() { return data; }}); },
  setInterval() {}, setTimeout() {}, clearTimeout() {},
  localStorage: {getItem() { return null; }, setItem() {}},
  navigator: {}, confirm() { return true; }};
var win = Object.assign({DS_V2: {lang: 'en'}}, stubs);
var names = ['document', 'window'].concat(Object.keys(stubs));
try {
  new Function(...names, src)(doc, win, ...Object.keys(stubs).map(k => stubs[k]));
  var hit = {dataset: {act: 'panel', key: ARGV[2]}};
  handlers.click({target: {closest() { return hit; }}, stopPropagation() {}});
  print(JSON.stringify({sheet: sheet.innerHTML}));
} catch (e) { print(JSON.stringify({error: String(e)})); }
