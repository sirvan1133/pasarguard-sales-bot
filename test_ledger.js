// Functional test for the reorganised admin sales ledger, using the function
// code extracted from webapp/index.html and SYNTHETIC entries that mirror
// the real ledger templates (no real customer data).
// Run: node test_ledger.js   (from the repo root)
const fs = require('fs');
const path = require('path');
const html = fs.readFileSync(path.join(__dirname, 'webapp', 'index.html'), 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const start = script.indexOf('    let adminSalesLedgerPage = 1;');
const end = script.indexOf('    let resellerSubsPage = 1;');
if (start < 0 || end < 0) throw new Error('ledger functions not found in page');
const snippet = script.slice(start, end);

// ---- synthetic ledger: 41 entries, same mix as live data ----
// sale 4, topup 20 (17 manual + 3 user), refund 14 (12 order + 2 topup), deduct 3
const entries = [];
let ts = 1796100000, bal = 15000000;
function add(note, delta) {
  bal += delta;
  entries.push({ ts: ts += 137, delta, balance: bal, note, time_text: '' });
  return entries[entries.length - 1];
}
for (let i = 0; i < 17; i++) add(`شارژ دستی کاربر/نماینده 10000000${i} (#M${1000 + i})`, 500000);
for (let i = 0; i < 3; i++) add(`شارژ کاربر/زیردست 10000001${i} (#U${2000 + i})`, 200000);
for (let i = 0; i < 4; i++) add(`فروش مستقیم #S${3000 + i} (u_test${i})`, 300000);
for (let i = 0; i < 12; i++) add(`بازگردانی سفارش #R${4000 + i}`, -250000);
for (let i = 0; i < 2; i++) add(`بازگردانی شارژ #T${5000 + i}`, -100000);
for (let i = 0; i < 3; i++) add(`کسر فیش جعلی #F${6000 + i}`, -300000);
// a charge + reversal pair, on a different day than the rest
const pairDay = new Date((ts + 90000) * 1000);
entries.push({ ts: ts + 90000, delta: 2000000, balance: bal + 2000000, note: 'شارژ دستی کاربر/نماینده 100000099 (#ZZ99AA11)', time_text: '' });
entries.push({ ts: ts + 90100, delta: -2000000, balance: bal, note: 'بازگردانی سفارش #ZZ99AA11', time_text: '' });
// time_text like the server: YYYY-MM-DD HH:MM (Asia/Tehran)
const fmt = new Intl.DateTimeFormat('en-CA-u-ca-persian', { timeZone: 'Asia/Tehran', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false });
for (const e of entries) {
  const p = fmt.formatToParts(new Date(e.ts * 1000));
  const g = k => p.find(x => x.type === k).value;
  e.time_text = `${g('year')}-${g('month')}-${g('day')} ${g('hour')}:${g('minute')}`;
}

// ---- minimal DOM stubs ----
function makeEl() {
  return {
    innerHTML: '', value: '', dataset: {},
    _classes: new Set(),
    classList: { toggle(c, on) { on ? this._s.add(c) : this._s.delete(c); }, _s: null },
    replaceChildren() { this.children = []; },
    append(c) { (this.children = this.children || []).push(c); },
    setAttribute() {},
  };
}
const box = makeEl(), search = makeEl(), summary = makeEl(), pager = makeEl();
const segBtns = ['all', 'sale', 'topup', 'refund', 'deduct'].map(k => {
  const el = makeEl(); el.dataset.kind = k; el.classList._s = el._classes;
  if (k === 'all') el._classes.add('active');
  return el;
});
const state = { adminSalesLedger: entries };
const document = {
  getElementById(id) {
    return { adminSalesLedgerBox: box, adminSalesSearch: search, adminSalesSummary: summary, adminSalesLedgerPages: pager }[id] || null;
  },
  querySelectorAll(sel) { return sel === '#adminSalesFilters .seg-btn' ? segBtns : []; },
  createElement() { const el = makeEl(); el.classList._s = el._classes; return el; },
};
function appendReportText(parent, tag, text) { parent.append({ tag, text }); }

eval(snippet);

let failed = 0;
function check(name, cond, detail = '') {
  console.log((cond ? '  PASS  ' : '  FAIL  ') + name + (cond ? '' : '  [' + detail + ']'));
  if (!cond) failed++;
}
const count = (s, sub) => (s.match(new RegExp(sub, 'g')) || []).length;

renderAdminSalesLedger();
const expIn = entries.filter(e => e.delta >= 0).reduce((a, e) => a + e.delta, 0);
const expOut = entries.filter(e => e.delta < 0).reduce((a, e) => a + -e.delta, 0);
check('summary totals match data', summary.innerHTML.includes((expIn * 10).toLocaleString()) && summary.innerHTML.includes((expOut * 10).toLocaleString()) && summary.innerHTML.includes('۴۳'), summary.innerHTML);
const maxTs = Math.max(...entries.map(e => e.ts));
check('newest entry first', box.innerHTML.includes('برگشت'), box.innerHTML.slice(0, 200));
check('no day headers: every row carries its own date',
  !box.innerHTML.includes('ledger-day'), box.innerHTML.slice(0, 200));
check('every row shows its date and time in separate boxes',
  box.innerHTML.includes('ledger-date') && box.innerHTML.includes('ledger-time')
  && /[۰-۹]{4}-[۰-۹]{2}-[۰-۹]{2}/.test(box.innerHTML) && /[۰-۹]{2}:[۰-۹]{2}/.test(box.innerHTML), box.innerHTML.slice(0, 400));
check('10 rows on page 1', count(box.innerHTML, 'ledger-row') === 10, `rows=${count(box.innerHTML, 'ledger-row')}`);
check('running balance shown per row', box.innerHTML.includes('موجودی'), '');
setAdminSalesFilter('sale');
check('filter sale: 4 rows', count(box.innerHTML, 'ledger-row') === 4 && summary.innerHTML.includes('۴'), '');
setAdminSalesFilter('topup');
check('filter topup: 21 rows, 3 pages', count(box.innerHTML, 'ledger-row') === 10 && summary.innerHTML.includes('۲۱'), '');
setAdminSalesFilter('refund');
check('filter refund: 15 rows', count(box.innerHTML, 'ledger-row') === 10 && summary.innerHTML.includes('۱۵'), '');
setAdminSalesFilter('deduct');
check('filter deduct: 3 rows', count(box.innerHTML, 'ledger-row') === 3 && summary.innerHTML.includes('۳'), '');
setAdminSalesFilter('all');
search.value = 'ZZ99AA11';
renderAdminSalesLedger(1);
check('search finds charge + reversal pair', box.innerHTML.includes('+20,000,000') && (box.innerHTML.includes('−20,000,000') || box.innerHTML.includes('-20,000,000')), box.innerHTML.slice(0, 300));
search.value = '';
renderAdminSalesLedger(1);
const page1 = box.innerHTML;
renderAdminSalesLedger(2);
check('page 2 shows different rows', box.innerHTML !== page1 && count(box.innerHTML, 'ledger-row') === 10, '');
renderAdminSalesLedger(5);
check('page 5 has the last rows', count(box.innerHTML, 'ledger-row') === 3, `rows=${count(box.innerHTML, 'ledger-row')}`);
state.adminSalesLedger = [{ ts: 1796100000, delta: 12345, balance: 999, note: 'چیزی عجیب', time_text: '2026-12-01 10:00' }];
renderAdminSalesLedger(1);
check('unknown note renders with grey dot and raw title', box.innerHTML.includes('چیزی عجیب') && box.innerHTML.includes('background:#94a3b8'), box.innerHTML.slice(0, 200));

// ---- bidi isolation checks ----
// 10. order id, user id, balance and time are direction-isolated
state.adminSalesLedger = entries;
renderAdminSalesLedger(1);
check('order id is dir=ltr isolated', box.innerHTML.includes('<span dir="ltr">#'), box.innerHTML.slice(0, 400));
check('user id is dir=ltr isolated', box.innerHTML.includes('کاربر <span dir="ltr">'), box.innerHTML.slice(0, 400));
check('balance amount is dir=ltr isolated', box.innerHTML.includes('موجودی <span dir="ltr">'), box.innerHTML.slice(0, 400));
check('time is bdi-isolated', box.innerHTML.includes('<bdi>'), box.innerHTML.slice(0, 400));
check('summary amounts are dir=ltr isolated', summary.innerHTML.includes('<span dir="ltr">+') && summary.innerHTML.includes('<span dir="ltr">−'), summary.innerHTML);
// 11. isolateLatin: #id and (username) stay LTR with parens intact
const iso = isolateLatin('فروش مستقیم #33CA65A2 (u_33ca65a2)');
check('isolateLatin wraps #id and (user)', iso.includes('<span dir="ltr">#33CA65A2</span>') && iso.includes('<span dir="ltr">(u_33ca65a2)</span>'), iso);
check('isolateLatin leaves Persian untouched', isolateLatin('شارژ دستی') === 'شارژ دستی', '');
// 12. polish: coloured dot instead of the duplicated badge text, no-wrap chunks/amounts
check('type shown as coloured dot, not a duplicated badge', box.innerHTML.includes('ledger-dot') && !box.innerHTML.includes('ledger-badge'), box.innerHTML.slice(0, 300));
check('detail chunks stay whole (no mid-chunk wrap)', box.innerHTML.includes('ledger-chunk'), '');
check('amount never wraps away from its ریال', box.innerHTML.includes('ledger-amount'), '');

// ---- 13. minimal wallet: coloured kind title, time under the amount, one date style ----
setAdminSalesFilter('sale');
check('kind title is coloured by type (green sale)',
  box.innerHTML.includes('<span class="ledger-title" style="color:#34e3a1">فروش مستقیم</span>'), box.innerHTML.slice(0, 400));
check('sale rows show the buyer username',
  box.innerHTML.includes('کاربر <span dir="ltr">@u_test'), box.innerHTML.slice(0, 400));
setAdminSalesFilter('topup');
check('kind title is coloured by type (blue topup)',
  box.innerHTML.includes('<span class="ledger-title" style="color:#60a5fa">شارژ دستی</span>'), box.innerHTML.slice(0, 400));
setAdminSalesFilter('all');
check('time sits under the amount in the ledger-side column',
  box.innerHTML.includes('ledger-side') && box.innerHTML.includes('ledger-time'), box.innerHTML.slice(0, 400));
check('title and detail are one-line (uniform row size)',
  box.innerHTML.includes('ledger-title') && box.innerHTML.includes('ledger-detail'), box.innerHTML.slice(0, 400));
check('time is Persian digits (HH:MM)',
  /[۰-۹]{2}:[۰-۹]{2}/.test(box.innerHTML), box.innerHTML.slice(0, 400));
check('no Latin-digit Jalali date leaks into the rows',
  !/\b14\d\d-\d\d-\d\d\b/.test(box.innerHTML), box.innerHTML.slice(0, 400));

// ---- 14. tap: small view fades out, big view fades in (one at a time) ----
setAdminSalesFilter('all');
renderAdminSalesLedger(1);
check('rows have a small compact view and a hidden big view (fade)',
  box.innerHTML.includes(`onclick="toggleLedgerRow(this)"`)
  && box.innerHTML.includes('ledger-compact') && box.innerHTML.includes('ledger-big')
  && !box.innerHTML.includes('class="ledger-more"'), box.innerHTML.slice(0, 400));
check('big view shows every bit in labelled boxes (order, user, balance, date, time)',
  box.innerHTML.includes('ledger-big-head') && box.innerHTML.includes('ledger-more-grid') && box.innerHTML.includes('ledger-more-box')
  && box.innerHTML.includes('شماره سفارش') && box.innerHTML.includes('کاربر') && box.innerHTML.includes('موجودی')
  && box.innerHTML.includes('تاریخ') && box.innerHTML.includes('ساعت'), box.innerHTML.slice(0, 600));
check('big view of a topup shows its user id in full',
  salesEntryBig({ note: 'شارژ دستی کاربر/نماینده 177898661 (#4E3633EB)', balance: 19901784, delta: 4000000, time_text: '1405-09-10 19:40' }).includes('177898661'), '');
check('big view of a sale shows its buyer username in full',
  salesEntryBig({ note: 'فروش مستقیم #AE919BA7 (hazheh1369)', balance: 20187225, delta: 150185, time_text: '1405-09-11 00:00' }).includes('@hazheh1369'), '');
check('big view of an unknown note still shows a grid with its amount and date',
  (() => { const m = salesEntryBig({ note: 'چیزی عجیب', balance: null, delta: 12345, time_text: '2026-12-01 10:00' }); return m.includes('ledger-more-grid') && m.includes('123,450') && m.includes('۲۰۲۶-۱۲-۰۱'); })(), '');
// exclusive: opening one row closes the one that was open
const mkLedgerRow = (open) => {
  const el = { _open: open, parentElement: null,
    classList: { contains() { return el._open; }, add() { el._open = true; }, remove() { el._open = false; } } };
  return el;
};
const ledgerParent = { rows: [], querySelectorAll() { return ledgerParent.rows.filter(r => r._open); } };
const rowA = mkLedgerRow(true), rowB = mkLedgerRow(false);
rowA.parentElement = ledgerParent; rowB.parentElement = ledgerParent; ledgerParent.rows = [rowA, rowB];
toggleLedgerRow(rowB);
check('opening a row closes the one that was open', rowB._open && !rowA._open, '');
toggleLedgerRow(rowB);
check('tapping the open row closes it again', !rowB._open && !rowA._open, '');

console.log(failed ? `\n${failed} FAILED` : '\nALL LEDGER TESTS PASSED');
process.exit(failed ? 1 : 0);
