// test_subs.js — checks for the home "active services" count and the
// compact expired-service cards in webapp/index.html (renderSubs).
// Runs the REAL renderSubs function from the file against a fake DOM.
// Usage: node test_subs.js [path/to/index.html]
const fs = require('fs');
const path = require('path');

const htmlPath = process.argv[2] || path.join(__dirname, 'webapp', 'index.html');
const html = fs.readFileSync(htmlPath, 'utf8');

let pass = 0, fail = 0;
function check(name, cond, extra) {
  if (cond) { pass++; console.log(`PASS ${name}`); }
  else { fail++; console.log(`FAIL ${name}${extra ? ' — ' + extra : ''}`); }
}
function count(str, sub) { return str.split(sub).length - 1; }

// --- 1. Home-page count: only active subs -------------------------------
check('home count filters to active only',
  html.includes("state.subs.filter(s => s.status === 'active').length"),
  'filter expression missing');
check('home count no longer uses all subs',
  !html.includes('state.subs.length} عدد'),
  'old count expression still present');

// --- 2. Extract the real renderSubs + ticketText and run them -----------
function extract(src, startMark, endMark, includeEnd) {
  const a = src.indexOf(startMark);
  if (a < 0) throw new Error('start not found: ' + startMark);
  const b = src.indexOf(endMark, a);
  if (b < 0) throw new Error('end not found: ' + endMark);
  return src.slice(a, includeEnd ? b + endMark.length : b);
}
const ticketTextSrc = extract(html, 'function ticketText', '\n    }', true);
const renderSubsSrc = extract(html, 'function renderSubs() {', '\n    async function revokeSub', false);

const box = { innerHTML: '' };
const search = { hidden: true };
const pages = { replaceChildren() {} };
const query = { value: '' };
const document = {
  getElementById(id) {
    if (id === 'subsList') return box;
    if (id === 'resellerSubSearch') return search;
    if (id === 'resellerSubPages') return pages;
    if (id === 'resellerSubQuery') return query;
    throw new Error('unexpected getElementById: ' + id);
  },
};

const subs = [
  { username: 'u_exp1', alias: '', status: 'expired', used_gb: 50, limit_gb: 50, rem_gb: 0, expire_text: '1405-09-08 17:24', rem_days: null, sub_url: '' },
  { username: 'u_active1', alias: 'سرویس اصلی', status: 'active', used_gb: 10, limit_gb: 50, rem_gb: 40, expire_text: '1405-10-01 12:00', rem_days: 30, sub_url: 'https://x/sub/1' },
  { username: 'u_dis1', alias: '', status: 'disabled', used_gb: 5, limit_gb: 30, rem_gb: 25, expire_text: '1405-10-20 00:00', rem_days: 20, sub_url: '' },
  { username: 'u_active2', alias: '', status: 'active', used_gb: 1, limit_gb: 30, rem_gb: 29, expire_text: '1405-11-15 00:00', rem_days: 45, sub_url: 'https://x/sub/2' },
];
const state = { subs, isReseller: false };
let resellerSubsPage = 1;
function showResellerSubsPage() {}

eval(ticketTextSrc);
eval(renderSubsSrc);
renderSubs();
const out = box.innerHTML;

// --- 3. Behaviour assertions --------------------------------------------
check('active subs sort before expired/disabled',
  out.indexOf('u_active1') < out.indexOf('u_exp1') &&
  out.indexOf('u_active2') < out.indexOf('u_dis1') &&
  out.indexOf('u_active1') < out.indexOf('u_dis1'),
  'order wrong');
check('non-active subs render compact (2 sub-expired cards)',
  count(out, 'sub-expired') === 2, `got ${count(out, 'sub-expired')}`);
check('full cards only for active subs (2 prog-wrap)',
  count(out, 'prog-wrap') === 2, `got ${count(out, 'prog-wrap')}`);
check('QR button only on active subs (2 QR buttons)',
  count(out, 'data-sub-act="qr"') === 2, `got ${count(out, 'data-sub-act="qr"')}`);
check('compact card keeps the renew button',
  out.includes('data-sub-act="renew" data-sub-user="u_exp1"') && out.includes('data-sub-act="renew" data-sub-user="u_dis1"'));
check('compact card shows the expiry date',
  out.includes('1405-09-08 17:24'));
check('compact card has no import buttons',
  count(out, 'Hiddify') === 2 && count(out, 'v2rayNG') === 4,
  `Hiddify=${count(out, 'Hiddify')} v2rayNG=${count(out, 'v2rayNG')} (expect 2/4: only the two active cards)`);
check('compact card is one slim row (expiry inline, no muted div)',
  count(out, '<div class="muted"') === 2 && count(out, '<span class="muted">') === 2,
  `muted divs=${count(out, '<div class="muted"')} inline spans=${count(out, '<span class="muted">')}`);
check('compact card CSS is slimmer',
  html.includes('.sub-expired { padding: 6px 10px; margin-bottom: 6px; opacity: .75; }'),
  'slim .sub-expired rule missing');
check('active card keeps usage text',
  out.includes('📦</span><span>مصرف:') && out.includes('📊</span><span>باقی‌مانده:') && out.includes('⏳</span><span>انقضا:') && out.includes('سرویس اصلی'));
check('status badges are Persian',
  out.includes('منقضی‌شده') && out.includes('غیرفعال'));

// --- 4. Home count logic (same filter as the page uses) -----------------
const activeCount = subs.filter(s => s.status === 'active').length;
check('mock data: 2 of 4 subs are active', activeCount === 2, `got ${activeCount}`);

// --- 5. Renew guide + discount rule (UX for old/external subs) --------
check('renew guide is a collapsed dropdown by default',
  html.includes('<details class="renew-guide"') && html.includes('ساب قدیمی دارید؟ راهنمای تمدید'));
check('renew guide box explains the 3 steps',
  html.includes('کپی لینک')
  && html.includes('همان اشتراک قبلی تمدید می‌شود'));
check('renew guide states the discount rule',
  html.includes('تخفیف تمدید فقط برای سرویس‌هایی است که با همین حساب در همین ربات ساخته شده‌اند، و فقط از دومین تمدید به بعد — اولین تمدید تخفیف ندارد.'));
check('shop renewal has no add-to-remaining choice; it states the renewal starts from scratch',
  !html.includes('id="renewModeAdd"') && !html.includes('id="renewModeFresh"')
  && !html.includes('افزودن به مانده')
  && html.includes('🔄 تمدید از صفر شروع می‌شود؛ ماندهٔ حجم و اعتبار قبلی به دورهٔ جدید منتقل نمی‌شود.')
  && html.includes('start_fresh: isRen,')
  && html.includes('start_fresh: !!state.renewTarget,'),
  'renewals are always from scratch now: no mode radios, the note is shown in the renew row, and calc/buy/quote send start_fresh for a renewal target');
check('shop renew row has the link-renew note element',
  html.includes('id="renewLinkNote"'));
check('startRenew toggles the note for link renews',
  html.includes("renewLinkNote').style.display = link ? 'block' : 'none'"));
check('admin renew-discount label names the rule',
  html.includes('تخفیف تمدید (٪، فقط سرویس‌های خود ربات، از تمدید دوم)'));

// --- 6. Profile tab is tidy: no duplicate identity card ----------------
// The identity lives in the topbar (full name, @handle, ID, tap-to-copy)
// and in the photo caption (name + @handle). The old 4-row identity card,
// the support shortcut (Tickets is one tap away in the bottom nav) and the
// static account summary are gone, with their JS fills and dead CSS.
check('profile has no duplicate identity card',
  !html.includes('id="profFirstName"') && !html.includes('id="profLastName"')
  && !html.includes('id="profUsernameVal"') && !html.includes('id="profUid"')
  && !html.includes('id="profUsernameRow"') && !html.includes('مشخصات کاربری')
  && !html.includes('.id-card'));
check('profile has no redundant support shortcut',
  !html.includes('پشتیبانی و تیکت‌ها') && !html.includes('تیکت‌های پشتیبانی من'));
check('profile has no static account summary',
  !html.includes('خلاصه حساب') && !html.includes('id="profRole"'));
check('profile keeps the photo, reseller card and order history',
  html.includes('profile-photo-card') && html.includes('id="resellerCard"')
  && html.includes('id="profOrdersList"') && html.includes('id="profOrdersSearch"'));
check('dead identity-card and copy-button CSS is gone',
  !html.includes('.id-card') && !html.includes('.copy-btn') && !html.includes('.id-value'));
check('copyUsername copies the @handle',
  html.includes('function copyUsername()') && html.includes("copyText(`@${state.user.username}`)"));
check('copyText falls back when the clipboard API is missing',
  html.includes('function fallbackCopy'));

// --- 7. Compact home identity (topbar) ----------------------------------
check('home topbar shows the full name (first + last)',
  html.includes("document.getElementById('uName').innerText = fullName"));
check('home topbar name is left-aligned and truncates with an ellipsis',
  html.includes('.user-meta h1 { margin: 0; font-size: 16px; font-weight: 800; text-align: left; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; }'));
check('home topbar identity is frameless: plain text lines, no box, no divider',
  html.includes('class="id-box"') && html.includes('id="uIdCopy"')
  && html.includes('id="uUsernameCopy"') && !html.includes('id-sep')
  && html.includes('no framed box, no divider'),
  'the id-box must carry no border/background and the divider must be gone');
check('balance is a row inside the identity block (no separate pill column)',
  !html.includes('.pill-bal') && !html.includes('class="pill-bal"')
  && html.includes('<div class="bal-row" id="topBal" dir="rtl"><span class="bal-tag">موجودی</span><span id="topBalAmt">')
  && html.includes('.bal-row { display: flex; align-items: baseline; gap: 6px;'),
  'one tidy stack — name, username, ID, balance — instead of a floating balance column');
check('balance row keeps its amount wiring (JS fills it, colour loop targets it)',
  html.includes('id="topBalAmt"') && html.includes("getElementById('topBalAmt').innerText = balStr;")
  && html.includes("#topBalAmt { display: inline; margin-top: 0; cursor: default; color: inherit;")
  && html.includes(".bal-row .bal-tag { font-size: .8em; font-weight: 700; color: var(--muted); cursor: default; }"),
  'the amount still gets its text and colour from the same JS; the label stays muted like USER / ID');
check('username and ID carry small ID / USER labels, 20% smaller than the value',
  html.includes('<span class="id-tag">USER</span>') && html.includes('<span class="id-tag">ID</span>')
  && !html.slice(html.indexOf('<div class="topbar">'), html.indexOf('id="blockedBanner"')).includes('🆔')
  && html.includes('.id-box .id-tag { font-size: .8em;')
  && html.includes('.id-box .id-text { display: flex; align-items: baseline; gap: 6px; min-width: 0; }'),
  'the labels are .8em (20% smaller) and share a baseline-aligned row with the value');
check('home topbar box spans the meta width so name and box align',
  html.includes('.id-box {') && html.includes('width: 100%;'));
check('home topbar box items copy on tap',
  html.includes('onclick="copyUid()"') && html.includes('onclick="copyUsername()"'));
check('a long balance cannot push the topbar wider than the screen (name clips)',
  html.includes('.brand { display: flex; align-items: center; gap: 8px; flex: 1; min-width: 0; }')
  && html.includes('.user-meta { flex: 1; min-width: 0; }')
  && html.includes('.id-hrow { display: flex; align-items: baseline; gap: 14px; flex-wrap: wrap; }'),
  'brand and user-meta must shrink (flex:1 + min-width:0) so a long Rial balance wraps the row and the name truncates instead of overflowing off the edge');
check('home topbar username is hidden when the user has none',
  html.includes("topUsername.hidden = !d.user.username"));
check('home topbar box keeps the handle LTR-isolated',
  html.includes('id="uUsernameHandle"') && html.includes('id="uIdNum"'));
check('long usernames truncate with dots inside the box',
  html.includes('#uUsernameHandle { overflow: hidden; text-overflow: ellipsis;'));
check('copy items have a tap motion',
  html.includes('.id-box .id-line:active') && html.includes('transform: scale(.97)'));
check('home topbar avatar is a fixed square (56px) so the topbar takes less room',
  html.includes('width: 56px; height: 56px; flex: none; border-radius: 8px;') && html.includes('font-size: 20px;')
  && html.includes('.user-meta h1 { margin: 0; font-size: 16px;'));
check('home topbar photo is a fixed square, centred next to the two text rows',
  html.includes('.brand { display: flex; align-items: center;')
  && html.includes('.avatar img { position: absolute; inset: 0; }'));
check('home topbar stays put across tabs (sticky header)',
  html.includes('.topbar {\n      position: sticky; top: 0; z-index: 20; background: var(--bg);'));
check('profile avatar flight: small topbar photo animates onto the big profile photo',
  html.includes('.avatar-fly {')
  && html.includes('position: fixed; z-index: 100; pointer-events: none;')
  && html.includes('function flyAvatar(fromEl, toEl, fromRect)')
  && html.includes("if (tab === 'profile' && fromTab !== 'profile')")
  && html.includes("else if (fromTab === 'profile' && tab !== 'profile')")
  && html.includes('flyAvatar(flyFrom, flyTo, flyFromRect)'));
check('flight hides the source instantly, target fades in (no dark gap)',
  html.includes("fromEl.style.transition = 'none';")
  && html.includes("toEl.style.transition = 'opacity .45s cubic-bezier(.22,1,.36,1)';")
  && html.includes("toEl.style.transition = '';")
  && html.includes("fromEl.style.transition = '';"));
check('flying clone shows the photo at once (no accent flash)',
  html.includes("fly.style.backgroundImage = 'url(\"' + srcUrl + '\")';")
  && html.includes("fly.style.backgroundSize = 'cover';"));
check('profile photo caption (name) sits on the left, filling the empty space',
  /\.profile-photo-caption \{[^}]*text-align: left;/.test(html));
check('topbar avatar does not shift sideways between tabs',
  html.includes('html { scrollbar-gutter: stable; overflow-x: hidden; }'));
check('home topbar identity block fills the width but can shrink (long balance wraps, name truncates)',
  html.includes('.topbar {\n      position: sticky; top: 0; z-index: 20; background: var(--bg);\n      display: flex; align-items: center; justify-content: flex-start; gap: 8px;')
  && html.includes('.brand { display: flex; align-items: center; gap: 8px; flex: 1; min-width: 0; }')
  && html.includes('.user-meta { flex: 1; min-width: 0; }')
  && html.includes('.id-box {\n      display: flex; flex-direction: column;'),
  'the brand is the only child of the topbar, so flex:1 fills the width without pushing anything away; min-width:0 lets it shrink so a long Rial balance wraps the row instead of clipping the name');
check('username, ID and balance share one horizontal row under the name',
  html.includes('.id-box {\n      display: flex; flex-direction: column;')
  && html.includes('<div class="id-box" dir="ltr">\n            <h1 id="uName">')
  && html.includes('.id-hrow { display: flex; align-items: baseline; gap: 14px; flex-wrap: wrap; }')
  && html.includes('<div class="id-hrow">')
  && html.includes('class="id-line" onclick="copyUsername()"')
  && html.includes('class="id-line" onclick="copyUid()"')
  && html.includes('class="bal-row" id="topBal" dir="rtl"'),
  'two rows total (name + one horizontal row) instead of four stacked rows');
check('no copy icon in the topbar (tapping a row still copies)',
  !html.slice(html.indexOf('<div class="topbar">'), html.indexOf('id="blockedBanner"')).includes('copy-ico')
  && !html.slice(html.indexOf('<div class="topbar">'), html.indexOf('id="blockedBanner"')).includes('📋')
  && html.includes('class="id-line" onclick="copyUsername()"')
  && html.includes('class="id-line" onclick="copyUid()"'),
  'the 📋 sat far from the text (space-between) and looked like a stray box');

// --- 8. Avatar flight (profile tab): run the real flyAvatar ----------
const radiusSrc = extract(html, 'function radiusOf(el) {', '\n    }', true);
const flySrc = extract(html, 'function flyAvatar(fromEl, toEl, fromRect) {', '\n    }', true);
const appendedFly = [];
document.body = { appendChild(el) { appendedFly.push(el); } };
document.createElement = (tag) => {
  const log = [];
  const style = new Proxy({}, {
    set(obj, prop, value) { log.push([prop, value]); obj[prop] = value; return true; },
    get(obj, prop) { return obj[prop]; },
  });
  return {
    tagName: tag.toUpperCase(),
    className: '',
    innerHTML: '',
    style,
    _styleLog: log,
    offsetWidth: 100,
    _listeners: {},
    setAttribute() {},
    addEventListener(type, fn) { this._listeners[type] = fn; },
    remove() { this._removed = true; },
  };
};
global.getComputedStyle = (el) => ({ borderRadius: (el && el._radius) || '0px' });
global.window = { matchMedia: () => ({ matches: false }) };
eval(radiusSrc);
eval(flySrc);
const mkFlyEl = (rect, inner, radius, parentRadius) => ({
  innerHTML: inner,
  style: {},
  _radius: radius,
  parentElement: parentRadius ? { _radius: parentRadius } : null,
  getBoundingClientRect: () => ({ ...rect }),
  querySelector: (sel) => inner.includes('<img') ? { currentSrc: 'photo.jpg', src: 'photo.jpg' } : null,
});
const flyFromEl = mkFlyEl({ top: 10, left: 400, width: 80, height: 90 }, '<img src="x">', '18px');
const flyToEl = mkFlyEl({ top: 120, left: 20, width: 350, height: 350 }, '<img src="x">', '0px', '12px');
const flyFromRect = flyFromEl.getBoundingClientRect();
const flyRan = flyAvatar(flyFromEl, flyToEl, flyFromRect);
const flyEl = appendedFly[0];
const flyLog = flyEl ? flyEl._styleLog : [];
check('avatar flight runs and creates one flying clone', flyRan === true && appendedFly.length === 1, `ran=${flyRan} appended=${appendedFly.length}`);
check('flying clone sits on the big photo rect (transform does the moving)',
  flyEl && flyEl.style.top === '120px' && flyEl.style.left === '20px' && flyEl.style.width === '350px' && flyEl.style.height === '350px',
  `top=${flyEl && flyEl.style.top}`);
check('flying clone starts at the small avatar via transform', (() => {
  const firstT = flyLog.find(([p]) => p === 'transform');
  return firstT && firstT[1].indexOf('translate(380px, -110px)') === 0 && firstT[1].indexOf('scale(0.228') !== -1;
})());
check('flying clone animates to the big photo via transform', (() => {
  const lastT = [...flyLog].reverse().find(([p]) => p === 'transform');
  return lastT && lastT[1] === 'translate(0px, 0px) scale(1, 1)';
})());
check('flying clone takes the big photo corner radius', flyEl && flyEl.style.borderRadius === '12px', `radius=${flyEl && flyEl.style.borderRadius}`);
check('flying clone animates transform only (GPU, no layout thrash)',
  html.includes('transition: transform .45s cubic-bezier(.22,1,.36,1);')
  && html.includes("fly.style.transform = 'translate(0px, 0px) scale(1, 1)';"));
check('profile tab hides the small avatar so the identity box stretches right',
  html.includes('.avatar.gone { display: none; }')
  && html.includes("topAv.classList.toggle('gone', tab === 'profile');"));
check('source hides instantly during the flight', flyFromEl.style.opacity === '0' && flyFromEl.style.transition === 'none');
check('target fades in over the flight (no dark gap)', flyToEl.style.transition === 'opacity .45s cubic-bezier(.22,1,.36,1)' && flyToEl.style.opacity === '');
check('flying clone shows the photo at once', flyEl && flyEl.style.backgroundImage === 'url("photo.jpg")' && flyEl.style.backgroundSize === 'cover');
check('flight finish reveals the target and removes the clone', (() => {
  if (flyEl && flyEl._listeners.transitionend) flyEl._listeners.transitionend();
  return flyEl._removed === true && flyToEl.style.opacity === '' && flyToEl.style.transition === '' && flyFromEl.style.transition === '';
})());
check('avatar flight respects reduced motion', (() => {
  global.window = { matchMedia: () => ({ matches: true }) };
  const r = flyAvatar(flyFromEl, flyToEl, flyFromRect);
  global.window = { matchMedia: () => ({ matches: false }) };
  return r === false && appendedFly.length === 1;
})());
check('avatar flight skips a zero-size rect', flyAvatar(flyFromEl, flyToEl, { top: 0, left: 0, width: 0, height: 0 }) === false);

// --- 9. Compact ticket rows: only the main details ----------------------
check('ticket rows use the compact ticket-row class',
  html.includes('.ticket-row {') && html.includes('padding: 7px 10px;')
  && html.includes('<div class="ticket-row"'));
check('ticket list rows no longer use the chunky stat-box',
  !html.includes('class="stat-box" style="margin-bottom:8px;cursor:pointer')
  && !html.includes('class="stat-box" style="margin-bottom:6px;cursor:pointer'));
check('regular-user ticket rows show only id, subject and status',
  !html.includes('updated_text'));
check('admin ticket rows show only the user (no category)',
  !html.includes("• ${ticketText(t.category || 'پشتیبانی')}"));
check('admin ticket meta line is the slim t-meta',
  html.includes('<div class="t-meta">کاربر:'));

// --- 10. Wallet: one date style, minimal cards ----------------------------
check('wallet cards are slimmer than the default card',
  html.includes('#page-wallet .card { padding: 10px 12px; margin-bottom: 6px; }'));
check('wallet hero balance is smaller',
  html.includes('id="walletBalBig" style="font-size:24px;font-weight:800;margin:6px 0 10px"'));
check('one date style: a shared ledgerDayTime helper splits day and time',
  html.includes('function ledgerDayTime(timeText)'));
check('user ledger shows the date and time in separate boxes under the amount',
  html.includes('const wlSorted') && html.includes('ledgerDayTime(e.time_text)')
  && html.includes('const whenHtml = `<div class="ledger-when">')
  && html.includes('<span class="ledger-date">')
  && html.includes('<span class="ledger-time">')
  && !html.includes('ledger-day')
  && !html.includes('<time dir="ltr">${e.time_text'));
check('ledger rows are compact with a money+time side column',
  html.includes('.info-row.ledger-row { display: block; padding: 6px 0; cursor: pointer; }')
  && html.includes('.ledger-side { text-align: left; flex: none; }')
  && html.includes('.ledger-time { font-size: 11px;'));
check('ledger rows fade from small to big on tap (one at a time)',
  html.includes(`onclick="toggleLedgerRow(this)"`)
  && html.includes('.ledger-compact { display: flex;')
  && html.includes('.ledger-big { max-height: 0; opacity: 0;')
  && html.includes(`.ledger-row.open .ledger-big { max-height: 300px; opacity: 1; }`)
  && html.includes(`.ledger-row.open .ledger-compact { max-height: 0; opacity: 0; }`)
  && html.includes('function toggleLedgerRow(el)')
  && html.includes('function salesEntryBig(e)'));
check('ledger rows are one size: one-line title + detail with ellipsis',
  html.includes('.ledger-title { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }')
  && html.includes('.ledger-detail { font-size: 11px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }')
  && html.includes('.ledger-compact > div:first-child { flex: 1; min-width: 0; }'));
check('date and time are separate coloured boxes',
  html.includes('.ledger-when { display: flex; gap: 4px; direction: ltr; }')
  && html.includes('.ledger-date { font-size: 11px; color: #60a5fa;')
  && html.includes('.ledger-time { font-size: 11px; color: #fbbf24;')
  && html.includes('box-shadow: inset 0 0 0 1px rgba(96,165,250,.45);')
  && html.includes('box-shadow: inset 0 0 0 1px rgba(251,191,36,.45);')
  && html.includes('.ledger-amount { white-space: nowrap; display: block; }'));

// --- S4/S8: admin settings form ---
check('S4 secret fields tell the admin an empty value keeps the stored secret',
  html.includes('backup_bot_token: "توکن ربات بکاپ؛ خالی بگذار تا حفظ شود."')
  && html.includes('panel_pass: "رمز ادمین پنل؛ خالی بگذار تا حفظ شود."'),
  'the ADMIN_HELP lines under the two secret fields must say an empty value keeps the stored secret');
check('S8 top-up ceiling is an admin setting in the form',
  html.includes('id="adm_topup_max_toman"')
  && html.includes('سقف شارژ کیف پول (ریال)')
  && html.includes("'max_pending_orders','topup_max_toman','pending_alert_minutes'"));

// --- Rial: every price the user sees is in Rial (1 Toman = 10 Rial) --------
// Internal storage stays in Toman; only the display unit changed.
check('no Toman anywhere in the MiniApp page', !html.includes('تومان') && !html.includes('تومانی'), 'a price label still says تومان');
check('fmtRial helper exists and converts Toman to Rial',
  html.includes('const fmtRial = t =>') && html.includes('* 10).toLocaleString()} ریال') && html.includes('const fmtRialFa = t =>'),
  'fmtRial/fmtRialFa must multiply by 10 and label ریال');
check('top-up pills are Rial amounts (1M / 2.5M / 5M)',
  html.includes('data-amt="1000000"') && html.includes('data-amt="2500000"') && html.includes('data-amt="5000000"')
  && html.includes('>۱ میلیون<') && html.includes('>۲٫۵ میلیون<') && html.includes('>۵ میلیون<')
  && html.includes('value="2,500,000"'),
  'the top-up pills and default input must be Rial');
check('top-up sends Toman to the API (Rial input divided by 10)',
  html.includes("amount: Math.round(amt / 10)") && html.includes('if (amt < 100000)'),
  'refreshTopupInfo/submitTopup must divide the Rial input by 10 and enforce the 100,000 Rial minimum');
check('copy buttons copy the Rial amount, not the Toman one',
  html.includes('data-copy="${escHtml(Number(state.exactToman || 0) * 10)}"') && html.includes('data-copy="${escHtml(Number(topupExactToman || 0) * 10)}"'),
  'pasting the Toman number into the bank app would transfer 10x too little');
check('transfer sends Toman to the API (Rial input divided by 10)',
  html.includes('amount: Math.round(amount / 10)') && html.includes('placeholder="حداقل 100,000"'),
  'doTransfer must divide the Rial input by 10');
check('admin money settings are shown in Rial and saved back as Toman',
  html.includes("? Number(s[k] || 0) * 10 : s[k]")
  && html.includes('? Math.round(parseNumInput(el) / 10) : el.value'),
  'the admin form must multiply money keys by 10 on fill and divide by 10 on save');
check('admin wallet adjust sends Toman (Rial input divided by 10)',
  html.includes('Math.round(parseNumInput(document.getElementById(\'admWalDelta\')) / 10)'),
  'admWalletAdjust must divide the Rial delta by 10');

// --- Unique USDT amount: the pay box shows the full 6-decimal amount ------
check('fmtUsdt helper shows the full USDT amount (up to 6 decimals, no trailing zeros)',
  html.includes('const fmtUsdt = u =>') && html.includes('.toFixed(6)'),
  'fmtUsdt must exist so the random suffix is visible');
check('pay box exact USDT amount uses fmtUsdt, not toFixed(2)',
  html.includes('state.exactUsdt = fmtUsdt(quote.usdt_amount)')
  && html.includes('topupExactUsdt = fmtUsdt(quote.usdt_amount)')
  && !html.includes('quote.usdt_amount.toFixed(2)'),
  'toFixed(2) would hide the random digits the user must actually pay');
check('pay box explains the random digits on the USDT amount',
  html.includes('ارقام انتهایی رندوم برای شناسایی دقیق فاکتور اضافه شده است'),
  'the user must know why the amount has extra digits');
check('open-quote lists show the full USDT amount too',
  html.includes('fmtUsdt(quote.usdt_amount)') && html.includes('fmtUsdt(q.usdt_amount || 0)'),
  'the receipt and admin quote lists must not truncate the amount to 2 decimals');

// --- 11. Guided "شروع کنید" wizard (MiniApp only) ----------------------
// One question at a time; the customer only taps a choice. The wizard
// never buys anything itself: it hands the collected choices to the
// existing shop flow. The direct home buttons stay for returning users.
check('home has a Start button (and the direct buttons stay)',
  html.includes('onclick="openWizard()"') && html.includes('🚀 شروع کنید')
  && html.includes("goTab('shop')") && html.includes('خرید سرویس')
  && html.includes('تمدید سرویس') && html.includes('claimTrial()'));
check('wizard modal exists with title, step counter, body and back button',
  html.includes('id="wizardModal"') && html.includes('id="wzTitle"')
  && html.includes('id="wzSteps"') && html.includes('id="wzBody"')
  && html.includes('id="wzBackBtn"') && html.includes('onclick="wzBack()"'));
check('wizard reuses the shop flow for checkout (no duplicate buy logic)',
  html.includes('function wzCheckout(method)')
  && html.includes('const { action, gb, gbCustom, months, renewTarget, renewLink } = wz;')
  && html.includes('if (gbCustom) onCustomGb(String(gb)); else selectGb(gb);')
  && html.includes('selectMonth(months);')
  && html.includes('startRenew(renewTarget, renewLink)')
  && !html.includes('renewModeFresh') && !html.includes('renewModeAdd')
  && html.includes("if (method === 'wallet') payWallet();")
  && html.includes('else openPayBox(method)')
  && html.includes('await calcPrice()'));
check('wizard renew-by-link resolves the link first and shows the sub info step',
  html.includes("wz.renewInfo = await api('renew_resolve', 'POST', { link: value });")
  && html.includes("wzGo('renew-info')")
  && html.includes("} else if (wz.step === 'renew-info') {")
  && !html.includes('function wzPickRenewMode(fresh)')
  && !html.includes('افزودن به مانده')
  && html.includes('تمدید از صفر شروع می‌شود؛ ماندهٔ حجم و اعتبار قبلی به دورهٔ جدید منتقل نمی‌شود.'),
  'after the link is entered the wizard must show the sub info and the note that the renewal starts from scratch (no mode question)');
check('wizard has custom GB and custom days inputs, regular users only',
  html.includes('id="wzCustomGbInput"') && html.includes('حجم دلخواه')
  && html.includes('id="wzCustomDaysInput"') && html.includes('روز دلخواه')
  && html.includes("if (!state.isReseller) {")
  && html.includes('function wzSubmitCustomGb()')
  && html.includes('function wzSubmitCustomDays()')
  && html.includes('wz.months = d / 30;'),
  'custom inputs must be gated on !state.isReseller and days convert to fractional months');
check('admin settings form has the three per-group package lists, no global list',
  !html.includes('id="adm_gb_options"') && !html.includes('id="adm_min_gb_user"')
  && html.includes('id="adm_gb_options_user"') && html.includes('بسته‌های کاربر (ربات مادر) — با کاما جدا کنید')
  && html.includes('id="adm_gb_options_reseller"') && html.includes('بسته‌های نماینده عادی — با کاما جدا کنید')
  && html.includes('id="adm_gb_options_reseller_dedicated"') && html.includes('بسته‌های نماینده اختصاصی — با کاما جدا کنید')
  && html.includes("'gb_options_user','gb_options_reseller','gb_options_reseller_dedicated'"),
  'the three per-group lists must round-trip through the fill and save key lists; the global gb_options is gone');
// Every admin setting has a one-line help (ADMIN_HELP) under it, so a new
// installer understands it; renderAdminHelp() inserts them on load.
{
  const helpBlock = html.match(/const ADMIN_HELP = \{([\s\S]*?)\};/);
  const helpKeys = helpBlock ? [...helpBlock[1].matchAll(/^\s+([a-z_0-9]+): "/gm)].map(x => x[1]) : [];
  const numIds = html.match(/const numIds = \[([^\]]+)\]/)[1];
  const fillKeys = [...numIds.matchAll(/'([^']+)'/g)].map(x => x[1]);
  const missing = fillKeys.filter(k => !helpKeys.includes(k));
  check('every admin setting has a help line (ADMIN_HELP covers the fill list)',
    helpBlock && helpKeys.length >= 40 && missing.length === 0,
    missing.length ? 'no help for: ' + missing.join(', ') : 'help entries: ' + helpKeys.length);
  check('ADMIN_HELP renders under each field (seg-groups included)',
    html.includes('function renderAdminHelp()') && html.includes("div.className = 'adm-help'")
    && html.includes("contains('seg-group')") && html.includes('.adm-help {'),
    'renderAdminHelp must place a .adm-help div after each input (after the .seg-group for segmented controls)');
  check('help lines are short one-liners',
    helpKeys.every(k => {
      const line = helpBlock[1].match(new RegExp('^\\s+' + k + ': "([^"]+)"', 'm'));
      return line && line[1].length > 15 && line[1].length < 220;
    }),
    'each help line must be a short sentence (15-220 chars)');
}
// --- Daily gift draw (lottery) admin form ---------------------------------
check('admin form has the daily gift draw settings (toggle + count/GB/days/hour/cooldown)',
  html.includes('id="adm_gift_enabled"') && html.includes("data-seg=\"adm_gift_enabled\"")
  && html.includes('id="adm_gift_count"') && html.includes('id="adm_gift_gb"')
  && html.includes('id="adm_gift_days"') && html.includes('id="adm_gift_hour"')
  && html.includes('id="adm_gift_cooldown_days"'),
  'the gift settings live in the admin form so the main admin and each dedicated reseller set their own');
check('admin form gift settings round-trip (fill list + save list + seg toggle)',
  html.includes("'gift_count','gift_gb','gift_days','gift_hour','gift_cooldown_days'")
  && html.includes("['trial_enabled','gift_enabled','force_join_enabled','maintenance_mode','backup_enabled']"),
  'the gift keys must be in numIds and the save list, and gift_enabled in the seg-control lists');
check('admin form has a manual draw-now button calling the gift endpoint',
  html.includes('onclick="runGiftDraw()"') && html.includes("async function runGiftDraw()")
  && html.includes("api('admin/run_gift_draw', 'POST', {})"),
  'the admin can run the draw whenever they want, without waiting for the automatic hour');
check('gift settings have help lines',
  ['gift_enabled','gift_count','gift_gb','gift_days','gift_hour','gift_cooldown_days'].every(k =>
    html.includes(k + ': "')),
  'ADMIN_HELP must explain the gift settings like every other setting');
// --- Admin settings form: unsaved edits must survive the 15s refresh ---
// The 15s interval reloads bootstrap on the admin tab; re-filling the
// settings form from the server wiped edits made since the last save
// (e.g. turning the gift draw on, then watching it flip back off).
check('admin settings form is not re-filled while the admin has unsaved edits',
  html.includes('let admSettingsDirty = false;')
  && html.includes('if (!admSettingsDirty) {')
  && html.includes("e.target.id.startsWith('adm_')")
  && html.includes('.seg-group[data-seg^="adm_"]'),
  'loadBootstrap must skip the settings fill when dirty; typing in an adm_ input or tapping a seg button marks it dirty');
check('saving settings clears the dirty flag so the next refresh fills again',
  html.includes('admSettingsDirty = false;')
  && html.includes("onclick=\"admSettingsDirty=false; loadBootstrap()\""),
  'saveAdminSettings clears the flag, and the manual refresh button discards unsaved edits and reloads');
// --- setSeg must not clobber Rial price fields --------------------------------
// The admin fill loop calls setSeg for every key after filling the Rial
// display (Toman x10). setSeg used to write the raw Toman value into ANY
// input with that id, so the price field showed Toman and the next save
// divided it by 10 again (15000 -> 1500 -> 150...); the reseller price
// eventually fell below its 100 floor and the whole save was rejected.
check('setSeg only writes hidden (segmented-control) inputs, never price fields',
  /function setSeg\(id, val\) \{[\s\S]*?if \(inp && inp\.type === 'hidden'\) inp\.value = String\(val\);/.test(html),
  'the Rial display (Toman x10) survives the fill, so prices are never divided twice');
// --- Gift winners card on the home tab ------------------------------------
// After a draw, every member must be able to see who won the prize.
check('home tab has a gift winners card (hidden until the first draw)',
  html.includes('id="giftWinnersCard"') && html.includes('id="giftWinnersList"')
  && html.includes('🎲 برندگان قرعه‌کشی روزانه'),
  'the card sits after the stats row and stays hidden while no draw has happened yet');
check('loadBootstrap fills the winners list from the bootstrap payload',
  html.includes("state.giftWinners = d.gift_winners || []")
  && html.includes('function renderGiftWinners()')
  && html.includes('renderGiftWinners();'),
  'renderGiftWinners shows name + prize + Jalali date per winner');
check('winner rows are clean: LTR-isolated username, prize on its own line, spaced rows',
  html.includes('class="gift-win-row"')
  && html.includes('<bdi dir="ltr">${ticketText(w.name')
  && html.includes('class="gift-win-prize"')
  && html.includes('class="gift-win-date"')
  && html.includes('.gift-win-row { display: flex;'),
  'the Latin handle cannot reorder against the Persian prize text, and rows have real padding + dividers');
check('winners list never clutters the home tab: latest 5 by default, toggle for the rest',
  html.includes('wins.slice(0, 5)')
  && html.includes('giftWinnersShowAll')
  && html.includes('نمایش همهٔ برندگان')
  && html.includes('نمایش کمتر'),
  'with 10 winners only 5 rows show until the user expands the list');
check('winners card has a gap above it (not stuck to the stats row)',
  html.includes('#giftWinnersCard { margin-top: 8px; }'),
  'the stats grid has margin-bottom 0, so the card needs its own top margin');
check('shop GB pills below the minimum are hidden, custom GB clamps to it',
  html.includes('const minGb = Math.max(1, parseInt(state.settings.min_gb) || 1);')
  && html.includes('.filter(g => g >= minGb)')
  && html.includes('if (!opts.length) opts = [minGb];')
  && html.includes('if (n < minGb) {')
  && html.includes('حداقل حجم خرید ${minGb} گیگ است.'),
  'the bootstrap sends the effective min_gb for the current user; pills below it never show');
check('wizard GB step and custom GB honour the same minimum',
  html.includes("let opts = (state.settings.gb_options || [10, 20, 30, 50, 100, 200]).filter(g => g >= minGb);")
  && html.includes('if (!n || n < minGb || n > 5000)'),
  'the wizard pills filter by min_gb and a custom GB below it is refused with a toast');
check('wizard option boxes are one size and one line (no wrapping)',
  html.includes('white-space: nowrap; min-height: 48px;')
  && html.includes('.wz-opt .wz-opt-label { overflow: hidden; text-overflow: ellipsis; min-width: 0; }')
  && html.includes('.wz-opt .wz-sub { font-size: 11.5px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; flex: 1; text-align: left; }'),
  'option labels and sub-labels must truncate with ellipsis, never wrap to a second line');
check('wizard inputs get the row width (the button no longer eats the row)',
  html.includes('.wz-link-row .btn { width: auto; flex: none; }'),
  'the .btn width:100% rule squeezes the input to a sliver inside a flex row');
check('the Start button is gold, not the purple of the other buttons',
  html.includes('background: linear-gradient(135deg, #f59e0b, #fbbf24);')
  && html.includes('color: #1a1200;')
  && html.includes('box-shadow: 0 6px 20px rgba(251, 191, 36, .35);'),
  'the start-cta must be a gold gradient with dark text, distinct from btn-primary purple');
check('custom days start at 30 (not 1)',
  html.includes('min="30" max="720"') && html.includes('d < 30 || d > 720')
  && html.includes('روز دلخواه باید بین ۳۰ تا ۷۲۰ روز باشد.'),
  'custom days are 30-720');
check('wizard trial choice reuses claimTrial',
  html.includes("if (action === 'trial') { closeWizard(); claimTrial(); return; }"));
check('home has a Buy Traffic button that opens the wizard to traffic',
  html.includes('id="trafficBtn"') && html.includes('onclick="openTrafficWizard()"')
  && html.includes('📦 خرید ترافیک — افزودن حجم به سرویس فعلی')
  && html.includes('function openTrafficWizard()')
  && html.includes("wzGo('traffic-pick')"),
  'the home button must open the wizard straight into the traffic flow');
check('shop has a traffic mode (badge + target row + start/clear functions)',
  html.includes('id="trafficBadge"') && html.includes('خرید ترافیک')
  && html.includes('id="trafficTargetRow"') && html.includes('id="trafficTargetName"')
  && html.includes('id="trafficPreview"')
  && html.includes('ترافیک به ماندهٔ فعلی اضافه می‌شود؛ انقضا بدون تغییر می‌ماند.')
  && html.includes('function startTraffic(uname, link = \'\')')
  && html.includes('function clearTrafficTarget(silent = false)')
  && html.includes('id="durationCard"'),
  'traffic mode must hide the duration card and show its own target row');
check('wizard has a Buy Traffic action with pick and link steps',
  html.includes("wzOpt('📦 خرید ترافیک', 'افزودن حجم به سرویس فعلی', \"wzPickAction('traffic')\")")
  && html.includes("} else if (wz.step === 'traffic-pick') {")
  && html.includes("} else if (wz.step === 'traffic-link') {")
  && html.includes('function wzPickTrafficSub(username)')
  && html.includes('function wzSubmitTrafficLink()')
  && html.includes("wzGo('traffic-pick')"),
  'the traffic action must offer the user\'s own active subs or a link');
check('wizard traffic skips the months step (traffic has no duration)',
  html.includes("wzGo(wz.action === 'traffic' ? 'pay' : 'months')")
  && html.includes("wzGo(wz.action === 'traffic' ? 'pay' : 'months');")
  && html.includes("wz.action === 'traffic'\n          ? `📦 ${wz.gb} گیگ · افزودن به سرویس فعلی (انقضا بدون تغییر)`"),
  'after GB the traffic flow goes straight to pay; the pay summary must say the expiry does not change');
check('wizard traffic checkout hands off to the shop traffic mode',
  html.includes("if (action === 'traffic') {")
  && html.includes('startTraffic(renewTarget, renewLink)')
  && html.includes('traffic_calc (price for the GB alone, expiry unchanged)'),
  'the wizard never buys traffic itself: it sets the shop traffic target and lets the shop pay');
check('shop calcPrice uses traffic_calc in traffic mode (no duration, no qty)',
  html.includes("const isTraffic = !!state.trafficTarget;")
  && html.includes("p = await api('traffic_calc', 'POST', tQuote);")
  && html.includes("if (durCard) durCard.style.display = isTraffic ? 'none' : 'block';")
  && html.includes("p.traffic_preview"),
  'traffic pricing is the GB alone; the duration card must hide in traffic mode');
check('shop wallet and card/USDT pay use the traffic endpoints in traffic mode',
  html.includes("const res = await api('buy_traffic_wallet', 'POST', { gb: state.gb, target_username: state.trafficLink ? '' : state.trafficTarget, renew_link: state.trafficLink, coupon, idempotency_key: idemKey });")
  && html.includes("kind: 'traffic', method, gb: state.gb, months: 0,")
  && html.includes("months: isTraffic ? 0 : state.months,"),
  'wallet buys traffic via buy_traffic_wallet; card/USDT quote kind=traffic with months 0');
check('each active sub has a Buy Traffic button next to Renew',
  html.includes('data-sub-act="traffic"') && html.includes('📦 خرید ترافیک</button>'),
  'the subs list must offer traffic on each active sub');
check('wizard has a back step and a close button',
  html.includes('function wzBack()') && html.includes('onclick="closeWizard()"'));
check('wizard choice buttons use the same font as the rest (Vazirmatn via inherit)',
  html.includes('.wz-opt {') && html.includes('font-family: inherit; background: rgba(255,255,255,.05)'),
  'the .wz-opt buttons had no font-family: inherit, so the browser default font showed instead of Vazirmatn');

// Run the REAL wizard step flow against a fake DOM.
// Async: the renew-link step resolves the link via the server, so the
// flow runs inside an async IIFE and the summary waits for it.
const wizardFlow = (async () => {
const wzSrc = extract(html, "    // --- Guided \"شروع کنید\" wizard", '\n    async function claimTrial()', false);
function mkWzEl() {
  return { textContent: '', innerHTML: '', value: '', style: {}, classList: { add() {}, remove() {} } };
}
const wzEls = { wzTitle: mkWzEl(), wzSteps: mkWzEl(), wzBody: mkWzEl(), wzBackBtn: mkWzEl(), wizardModal: mkWzEl(), wzRenewLinkInput: mkWzEl(), wzTrafficLinkInput: mkWzEl(), wzCustomGbInput: mkWzEl(), wzCustomDaysInput: mkWzEl(), wzRenewLinkBtn: mkWzEl(), wzTrafficLinkBtn: mkWzEl() };
const wzDocument = { getElementById(id) { return wzEls[id] || mkWzEl(); } };
const wzState = { settings: { gb_options: [10, 30, 100], min_gb: 20 }, isReseller: false, subs: [
  { username: 'u1', alias: 'سرویس اصلی', limit_gb: 30, expire_text: '1405-10-01', status: 'active' },
  { username: 'u2', alias: '', limit_gb: 100, expire_text: '1405-11-01', status: 'expired' },
] };
const wzCalls = [];
const wzStubs = {
  document: wzDocument, state: wzState,
  ticketText: s => s,
  showToast: msg => wzCalls.push(['toast', msg]),
  claimTrial: () => wzCalls.push(['claimTrial']),
  api: async (path, method, body) => {
    wzCalls.push(['api', path, body]);
    if (path === 'renew_resolve') {
      return { username: 'u9', status: 'active', limit_gb: 100, used_gb: 29.65, remaining_gb: 70.35, has_remaining: true, expire_text: '1405-10-11 11:06' };
    }
    throw new Error('unexpected api call ' + path);
  },
  selectGb: g => wzCalls.push(['selectGb', g]),
  onCustomGb: v => wzCalls.push(['onCustomGb', v]),
  selectMonth: m => wzCalls.push(['selectMonth', m]),
  startRenew: (u, l) => wzCalls.push(['startRenew', u, l]),
  startTraffic: (u, l) => wzCalls.push(['startTraffic', u, l]),
  clearRenewTarget: () => wzCalls.push(['clearRenewTarget']),
  clearTrafficTarget: () => wzCalls.push(['clearTrafficTarget']),
  goTab: t => wzCalls.push(['goTab', t]),
  calcPrice: async () => { wzCalls.push(['calcPrice']); },
  payWallet: () => wzCalls.push(['payWallet']),
  openPayBox: m => wzCalls.push(['openPayBox', m]),
};
const wzFn = new Function('document', 'state', 'ticketText', 'showToast', 'claimTrial', 'api',
  'selectGb', 'onCustomGb', 'selectMonth', 'startRenew', 'startTraffic', 'clearRenewTarget', 'clearTrafficTarget', 'goTab', 'calcPrice',
  'payWallet', 'openPayBox',
  wzSrc + '\nreturn { openWizard, closeWizard, wzGo, wzBack, wzPickAction, wzPickGb, wzPickMonths, wzPickRenewSub, wzPickTrafficSub, wzSubmitRenewLink, wzSubmitTrafficLink, wzSubmitCustomGb, wzSubmitCustomDays, wzCheckout, openTrafficWizard, getWz: () => wz };');
const WZ = wzFn(wzDocument, wzState, wzStubs.ticketText, wzStubs.showToast, wzStubs.claimTrial, wzStubs.api,
  wzStubs.selectGb, wzStubs.onCustomGb, wzStubs.selectMonth, wzStubs.startRenew, wzStubs.startTraffic, wzStubs.clearRenewTarget, wzStubs.clearTrafficTarget,
  wzStubs.goTab, wzStubs.calcPrice, wzStubs.payWallet, wzStubs.openPayBox);

WZ.openWizard();
check('wizard opens on the action step (buy / renew / trial) with no back button',
  wzEls.wzTitle.textContent.includes('چه کاری')
  && wzEls.wzBody.innerHTML.includes('خرید سرویس جدید')
  && wzEls.wzBody.innerHTML.includes('تمدید سرویس')
  && wzEls.wzBody.innerHTML.includes('تست رایگان')
  && wzEls.wzSteps.textContent.includes('۱')
  && wzEls.wzBackBtn.style.display === 'none');
WZ.wzPickAction('buy');
check('buy path asks for GB (from the shop options, pills below the minimum hidden)',
  wzEls.wzTitle.textContent.includes('حجمی')
  && !wzEls.wzBody.innerHTML.includes('10 گیگ')
  && wzEls.wzBody.innerHTML.includes('30 گیگ')
  && wzEls.wzBody.innerHTML.includes('100 گیگ')
  && wzEls.wzBackBtn.style.display !== 'none');
WZ.wzPickGb(30);
check('after GB it asks for the duration',
  wzEls.wzTitle.textContent.includes('مدت اعتبار')
  && wzEls.wzBody.innerHTML.includes('۱ ماهه')
  && wzEls.wzBody.innerHTML.includes('۱۲ ماهه'));
WZ.wzPickMonths(3);
check('after the duration it asks how to pay',
  wzEls.wzTitle.textContent.includes('پرداخت')
  && wzEls.wzBody.innerHTML.includes('کیف پول')
  && wzEls.wzBody.innerHTML.includes('کارت‌به‌کارت')
  && wzEls.wzBody.innerHTML.includes('تتر'));
WZ.wzBack();
check('back returns to the duration step',
  wzEls.wzTitle.textContent.includes('مدت اعتبار'));
WZ.wzBack();
check('back again returns to the GB step',
  wzEls.wzTitle.textContent.includes('حجمی'));
WZ.wzBack();
check('back from GB returns to the action step',
  wzEls.wzTitle.textContent.includes('چه کاری'));
WZ.wzPickAction('renew');
check('renew path lists the user services to pick',
  wzEls.wzTitle.textContent.includes('کدام سرویس')
  && wzEls.wzBody.innerHTML.includes('u1')
  && wzEls.wzBody.innerHTML.includes('u2')
  && wzEls.wzBody.innerHTML.includes('تمدید با لینک اشتراک'));
WZ.wzPickRenewSub('u2');
check('picking a service goes to the GB step',
  wzEls.wzTitle.textContent.includes('حجمی'));
WZ.wzPickGb(100); WZ.wzPickMonths(6);
check('renew path also ends at the payment step',
  wzEls.wzTitle.textContent.includes('پرداخت'));
WZ.openWizard();
WZ.wzPickAction('renew');
WZ.wzGo('renew-link');
check('link step asks for the subscription link',
  wzEls.wzTitle.textContent.includes('لینک سابسکریپشن')
  && wzEls.wzBody.innerHTML.includes('wzRenewLinkInput'));
wzEls.wzRenewLinkInput.value = 'not-a-link';
WZ.wzSubmitRenewLink();
check('a bad link is refused with a toast, staying on the link step',
  wzCalls.some(c => c[0] === 'toast') && wzEls.wzTitle.textContent.includes('لینک سابسکریپشن'));
wzEls.wzRenewLinkInput.value = 'https://panel.example/sub/abc123';
await WZ.wzSubmitRenewLink();
check('a good link resolves and shows the sub info step (not GB yet)',
  wzEls.wzTitle.textContent.includes('اطلاعات اشتراک')
  && wzEls.wzBody.innerHTML.includes('<bdi dir="ltr">u9</bdi>')
  && wzEls.wzBody.innerHTML.includes('۷۰٫۳۵')
  && wzEls.wzBody.innerHTML.includes('1405-10-11'));
check('the sub info card is full-width and right-aligned, with the Latin username isolated',
  html.includes('.wz-sub-info { width: 100%; box-sizing: border-box; text-align: right;')
  && wzEls.wzBody.innerHTML.includes('class="stat-box wz-sub-info"'),
  'the username line used to flip to LTR (🆔 on the wrong side) and the card looked left-aligned');
check('the info step states the renewal starts from scratch (no mode question)',
  wzEls.wzBody.innerHTML.includes('تمدید از صفر شروع می‌شود؛ ماندهٔ حجم و اعتبار قبلی به دورهٔ جدید منتقل نمی‌شود.')
  && wzEls.wzBody.innerHTML.includes('ادامه')
  && !wzEls.wzBody.innerHTML.includes('افزودن به مانده'));
WZ.wzPickGb(30); WZ.wzPickMonths(1);
await WZ.wzCheckout('wallet');
check('checkout hands the renewal to the shop (startRenew, then the shop pays)',
  wzCalls.some(c => c[0] === 'startRenew' && c[1] === 'تمدید با لینک اشتراک')
  && wzCalls.some(c => c[0] === 'calcPrice')
  && wzCalls.some(c => c[0] === 'payWallet'));
WZ.openWizard();
WZ.wzPickAction('renew'); WZ.wzGo('renew-link');
WZ.getWz().renewInfo = { username: 'u0', status: 'expired', limit_gb: 30, used_gb: 30, remaining_gb: 0, has_remaining: false, expire_text: '' };
WZ.wzGo('renew-info');
check('when the sub has no volume left, the info step still shows the from-scratch note and Continue',
  wzEls.wzBody.innerHTML.includes('u0')
  && wzEls.wzBody.innerHTML.includes('تمدید از صفر شروع می‌شود؛ ماندهٔ حجم و اعتبار قبلی به دورهٔ جدید منتقل نمی‌شود.')
  && !wzEls.wzBody.innerHTML.includes('افزودن به مانده')
  && wzEls.wzBody.innerHTML.includes('ادامه'));
WZ.openWizard();
WZ.wzPickAction('trial');
check('trial choice hands off to claimTrial',
  wzCalls.some(c => c[0] === 'claimTrial'));

// Buy Traffic: pick an active sub (or a link) -> GB -> pay, no months.
WZ.openWizard();
WZ.wzPickAction('traffic');
check('traffic path lists only the ACTIVE services to pick',
  wzEls.wzTitle.textContent.includes('به کدام سرویس')
  && wzEls.wzBody.innerHTML.includes('u1')
  && !wzEls.wzBody.innerHTML.includes('u2')
  && wzEls.wzBody.innerHTML.includes('خرید ترافیک با لینک اشتراک'),
  'an expired sub cannot receive traffic (the expiry never changes)');
WZ.wzPickTrafficSub('u1');
check('picking a service for traffic goes to the GB step',
  wzEls.wzTitle.textContent.includes('حجمی'));
WZ.wzPickGb(30);
check('traffic skips the months step and goes straight to pay',
  wzEls.wzTitle.textContent.includes('پرداخت')
  && wzEls.wzBody.innerHTML.includes('افزودن به سرویس فعلی (انقضا بدون تغییر)')
  && !wzEls.wzBody.innerHTML.includes('ماهه'));
const _trafCallsBefore = wzCalls.length;
await WZ.wzCheckout('wallet');
check('traffic checkout hands off to the shop traffic mode (startTraffic, no selectMonth)',
  wzCalls.slice(_trafCallsBefore).some(c => c[0] === 'startTraffic' && c[1] === 'u1')
  && wzCalls.slice(_trafCallsBefore).some(c => c[0] === 'calcPrice')
  && wzCalls.slice(_trafCallsBefore).some(c => c[0] === 'payWallet')
  && !wzCalls.slice(_trafCallsBefore).some(c => c[0] === 'selectMonth'));
WZ.openWizard();
WZ.wzPickAction('traffic');
WZ.wzGo('traffic-link');
check('traffic link step asks for the subscription link',
  wzEls.wzTitle.textContent.includes('لینک سابسکریپشن')
  && wzEls.wzBody.innerHTML.includes('wzTrafficLinkInput'));
wzEls.wzTrafficLinkInput.value = 'not-a-link';
WZ.wzSubmitTrafficLink();
check('a bad traffic link is refused with a toast, staying on the link step',
  wzCalls.some(c => c[0] === 'toast') && wzEls.wzTitle.textContent.includes('لینک سابسکریپشن'));
wzEls.wzTrafficLinkInput.value = 'https://panel.example/sub/abc123';
await WZ.wzSubmitTrafficLink();
check('a good traffic link resolves and goes to the GB step',
  wzEls.wzTitle.textContent.includes('حجمی')
  && WZ.getWz().renewTarget === 'خرید ترافیک با لینک اشتراک');
WZ.openTrafficWizard();
check('the home traffic button opens the wizard straight into traffic-pick',
  wzEls.wzTitle.textContent.includes('به کدام سرویس')
  && WZ.getWz().action === 'traffic');

// Custom GB + custom days (regular users only).
WZ.openWizard();
WZ.wzPickAction('buy');
check('GB step hides pills below the minimum (10 GB hidden, 30 and 100 shown)',
  wzEls.wzBody.innerHTML.includes('30 گیگ') && wzEls.wzBody.innerHTML.includes('100 گیگ')
  && !wzEls.wzBody.innerHTML.includes('10 گیگ'),
  'gb_options [10,30,100] with min_gb 20 must show only 30 and 100');
check('GB step shows the custom-volume input for a regular user',
  wzEls.wzBody.innerHTML.includes('wzCustomGbInput')
  && wzEls.wzBody.innerHTML.includes('حجم دلخواه'));
wzEls.wzCustomGbInput.value = '10';
WZ.wzSubmitCustomGb();
check('a custom GB below the minimum is refused with a toast, staying on the GB step',
  wzCalls.some(c => c[0] === 'toast') && wzEls.wzTitle.textContent.includes('حجمی'));
wzEls.wzCustomGbInput.value = '0';
WZ.wzSubmitCustomGb();
check('a custom GB outside 1-5000 is refused with a toast, staying on the GB step',
  wzCalls.some(c => c[0] === 'toast') && wzEls.wzTitle.textContent.includes('حجمی'));
wzEls.wzCustomGbInput.value = '75';
WZ.wzSubmitCustomGb();
check('a custom GB of 75 goes to the duration step',
  wzEls.wzTitle.textContent.includes('مدت اعتبار') && WZ.getWz().gb === 75 && WZ.getWz().gbCustom === true);
check('duration step shows the custom-days input for a regular user',
  wzEls.wzBody.innerHTML.includes('wzCustomDaysInput')
  && wzEls.wzBody.innerHTML.includes('روز دلخواه'));
wzEls.wzCustomDaysInput.value = '999';
WZ.wzSubmitCustomDays();
check('custom days outside 30-720 are refused with a toast, staying on the duration step',
  wzCalls.some(c => c[0] === 'toast') && wzEls.wzTitle.textContent.includes('مدت اعتبار'));
wzEls.wzCustomDaysInput.value = '15';
WZ.wzSubmitCustomDays();
check('custom days below 30 are refused too (minimum is 30 days)',
  wzCalls.some(c => c[0] === 'toast') && wzEls.wzTitle.textContent.includes('مدت اعتبار'));
wzEls.wzCustomDaysInput.value = '45';
WZ.wzSubmitCustomDays();
check('45 custom days become 1.5 months and the pay step shows "۴۵ روز"',
  WZ.getWz().days === 45 && WZ.getWz().months === 1.5
  && wzEls.wzTitle.textContent.includes('پرداخت')
  && wzEls.wzBody.innerHTML.includes('۴۵ روز')
  && wzEls.wzBody.innerHTML.includes('75 گیگ'));
WZ.openWizard();
wzState.isReseller = true;
WZ.wzPickAction('buy');
check('a reseller sees no custom GB input (standard pills only)',
  !wzEls.wzBody.innerHTML.includes('wzCustomGbInput'));
WZ.wzPickGb(30);
check('a reseller sees no custom days input either',
  !wzEls.wzBody.innerHTML.includes('wzCustomDaysInput'));
wzState.isReseller = false;
})();

// --- 12. Home tab is calm: receipt only when needed, slim stats, no Telegram card ---
const homeHtml = html.slice(html.indexOf('id="page-home"'), html.indexOf('id="page-shop"'));
const profileHtml = html.slice(html.indexOf('id="page-profile"'), html.indexOf('<!-- Bottom Navigation -->'));
check('receipt card is hidden by default and only appears with open quotes',
  homeHtml.includes('id="receiptCard" hidden')
  && html.includes('card.hidden = button.disabled;')
  && html.includes('// The receipt card only exists when there is something to resume;'),
  'the receipt card must start hidden and be shown by updateReceiptAvailability');
check('home stats are one slim row: balance + active services, no header, no action boxes',
  homeHtml.includes('class="stats-grid home-stats"')
  && homeHtml.includes('id="homeBal"') && homeHtml.includes('id="homeSubsCnt"')
  && !homeHtml.includes('آمار و عملکرد شما')
  && !homeHtml.includes('پشتیبانی تیکتی')
  && !homeHtml.includes('class="stat-box" onclick="claimTrial()"')
  && html.includes('.home-stats .stat-box { padding: 8px 12px; }'),
  'home keeps only the two status numbers, in a slim row without a section header (the trial is a slim button below the tiles, not a stat box)');
check('the Telegram menu card is gone entirely (not home, not profile)',
  !homeHtml.includes('ربات تلگرام') && !homeHtml.includes('sendBotMenu()')
  && !profileHtml.includes('ربات تلگرام') && !profileHtml.includes('sendBotMenu()')
  && !html.includes('function sendBotMenu()'),
  'the user asked to delete the Telegram menu card outright; it is not needed anywhere');
check('home still has the gold Start button and the three direct tiles',
  homeHtml.includes('start-cta') && homeHtml.includes('خرید سرویس')
  && homeHtml.includes('سرویس‌های من') && homeHtml.includes('تمدید سرویس'));
check('home has a slim trial button back (calls the same claimTrial as the wizard)',
  homeHtml.includes('class="btn trial-cta"') && homeHtml.includes('onclick="claimTrial()"')
  && homeHtml.includes('تست رایگان') && html.includes('.trial-cta {')
  && homeHtml.indexOf('trial-cta') > homeHtml.indexOf('hero-tiles')
  && homeHtml.indexOf('trial-cta') < homeHtml.indexOf('home-stats'),
  'the trial button sits between the hero tiles and the stats row, full-width and green-tinted');
check('trial button has an id and a disabled+faded state driven by the bootstrap',
  homeHtml.includes('id="trialBtn"')
  && html.includes('function updateTrialButton()')
  && html.includes('updateTrialButton();')
  && html.includes('.trial-cta:disabled { opacity: .45; }')
  && html.includes('trial_next_at'),
  'loadBootstrap must refresh the trial button from user.trial_next_at');
check('trial button shows the next-claim time (days, then hours)',
  html.includes('function trialRemainText(nextAt)')
  && html.includes('روز دیگر') && html.includes('ساعت دیگر'),
  'the disabled button must say when the next trial is available');

// Run the REAL trial-button logic against a fake DOM.
const trialSrc = extract(html, '    // Remaining time until the next trial', '\n    async function claimTrial()', false);
function mkTrialBtn() { return { disabled: false, innerText: '' }; }
const trialBtn = mkTrialBtn();
const trialDocument = { getElementById(id) { return id === 'trialBtn' ? trialBtn : null; } };
const trialState = { user: {} };
const trialFn = new Function('document', 'state', trialSrc + '\nreturn { trialRemainText, updateTrialButton };');
const TR = trialFn(trialDocument, trialState);
trialState.user = { trial_enabled: true, trial_next_at: 0 };
TR.updateTrialButton();
check('trial button is enabled with the normal label when the trial is available',
  trialBtn.disabled === false && trialBtn.innerText.includes('یک گیگ، یک ساعت'),
  trialBtn.innerText);
const _nowS = Math.floor(Date.now() / 1000);
trialState.user = { trial_enabled: true, trial_next_at: _nowS + 3 * 86400 };
TR.updateTrialButton();
check('trial button is disabled and shows the next time in cooldown',
  trialBtn.disabled === true && trialBtn.innerText.includes('روز دیگر'),
  trialBtn.innerText);
trialState.user = { trial_enabled: true, trial_next_at: _nowS + 5 * 3600 };
TR.updateTrialButton();
check('trial button shows hours when the next trial is less than a day away',
  trialBtn.disabled === true && trialBtn.innerText.includes('ساعت دیگر'),
  trialBtn.innerText);
trialState.user = { trial_enabled: false, trial_next_at: 0 };
TR.updateTrialButton();
check('trial button is disabled when trials are switched off',
  trialBtn.disabled === true && trialBtn.innerText.includes('غیرفعال'),
  trialBtn.innerText);
trialState.user = { trial_enabled: true, trial_next_at: _nowS - 10 };
TR.updateTrialButton();
check('trial button is enabled again once the cooldown has passed',
  trialBtn.disabled === false, trialBtn.innerText);
const _wzSeg = html.slice(html.indexOf('id="wizardModal"'), html.indexOf('<div class="container">'));
const _wzTail = _wzSeg.slice(_wzSeg.lastIndexOf('</div>') + 6);
check('no stray content renders above the home container (QR-modal leftover)',
  !html.includes('ارسال در تلگرام') && !_wzTail.includes('<button'),
  'a leftover QR button row used to sit loose in <body> before the container and show at the top of home');
// --- toggleAutoRenew must not re-render the subs list --------------------
// A full renderSubs() rebuilds the reseller <details> cards (closed by
// default), so tapping the auto-renew toggle collapsed the open card.
const toggleAutoRenewSrc = extract(html, 'async function toggleAutoRenew', '\n    async function deleteResellerSub', false);
check('toggleAutoRenew updates the button in place (no renderSubs, reseller card stays open)',
  !toggleAutoRenewSrc.includes('renderSubs()') && toggleAutoRenewSrc.includes("querySelectorAll('[data-sub-act=\"autorenew\"]')"),
  'toggleAutoRenew still re-renders the list');
// --- QR modal: sub link + sub name are one-click copyable ----------------
check('QR modal has one-click copy buttons for the sub link and the sub name',
  html.includes("📋 کپی لینک اشتراک") && html.includes("copyText(document.getElementById('qrSubUrl').textContent)") &&
  html.includes("📋 کپی نام اشتراک") && html.includes('copyQrSubName()'),
  'QR modal copy buttons missing');
const openQrSrc = extract(html, 'function openQr(', '\n    function copyQrSubName', false);
check('QR modal shows the sub name (alias or username) in its details',
  openQrSrc.includes('🏷 ${sub.alias}') && openQrSrc.includes('qrSubName = sub.alias || sub.username'),
  'QR details do not show the sub name');
// --- QR modal: send/copy ALL sub info, like the chat sub message -----------
check('QR modal has a copy-full-info button',
  html.includes('📋 کپی اطلاعات کامل') && html.includes('copyQrFullInfo()'),
  'QR modal copy-full-info button missing');
check('openQr builds the full share text (package, status, usage, expiry, link)',
  openQrSrc.includes('qrShareText = qrInfoText') && openQrSrc.includes('🔗 لینک اشتراک:') &&
  openQrSrc.includes('📊 وضعیت:') && openQrSrc.includes('⏳ انقضا:') && openQrSrc.includes('sub.months'),
  'openQr does not build the full share text');
const shareSrc = extract(html, 'function shareQrSubscription(', '\n    function closeQr', false);
check('share sends the sub via inline mode (QR photo + full caption, like the chat)',
  shareSrc.includes("switchInlineQuery('sub:' + qrSubUsername") && shareSrc.includes('t.me/share/url'),
  'share does not use inline mode');

wizardFlow.then(() => {
  console.log(`\n${pass} passed, ${fail} failed`);
  process.exit(fail ? 1 : 0);
}).catch(e => { console.error('wizard flow crashed:', e); process.exit(1); });
