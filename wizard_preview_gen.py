#!/usr/bin/env python3
"""Build a static preview of the home tab + the guided "شروع کنید" wizard.

Extracts the REAL <style>, the home tab and the wizard modal from
webapp/index.html, then renders the wizard in three states (action / GB /
payment) with mock data, so the flow can be seen without a live server.
Usage: python3 wizard_preview_gen.py [output.html]"""
import re, sys
from pathlib import Path

SRC = Path(__file__).parent / 'webapp' / 'index.html'
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path('/tmp/wizard-preview.html')
html = SRC.read_text()

style = re.search(r'<style>(.*?)</style>', html, re.S).group(1)
home = re.search(r'(<div id="page-home".*?)\n    <!-- PAGE 2: SHOP -->', html, re.S).group(1)
# The wizard modal markup (static part only).
modal = re.search(r'(<div id="wizardModal".*?</div>\n  </div>)', html, re.S).group(1)

# The home tab references JS-filled ids; fill the mock values statically.
home = home.replace('id="homeBal">0 ت<', 'id="homeBal">۱٬۲۵۰٬۰۰۰ ت<')
home = home.replace('id="homeSubsCnt">0 عدد<', 'id="homeSubsCnt">۲ عدد<')
# The receipt button is disabled until bootstrap; make it look live.
home = home.replace('id="receiptRequestsButton" disabled', 'id="receiptRequestsButton"')
# The topbar/avatar are outside page-home; add a small mock topbar.
topbar = '''<div class="topbar"><div class="brand"><div class="avatar" id="uAvatar"><span>س</span></div>
<div class="user-meta"><div class="id-box" dir="ltr"><h1 id="uName">Sirvan Ahmadi</h1>
<div class="id-hrow">
<span class="id-line" id="uUsernameCopy"><span class="id-text"><span class="id-tag">USER</span> <bdi id="uUsernameHandle">@ahmadisirvan1</bdi></span></span>
<span class="id-line" id="uIdCopy"><span class="id-text"><span class="id-tag">ID</span> <bdi id="uIdNum">5842503635</bdi></span></span>
<div class="bal-row" id="topBal" dir="rtl"><span class="bal-tag">موجودی</span><span id="topBalAmt">۱٬۲۵۰٬۰۰۰ تومان</span></div>
</div></div></div></div></div>'''

def wizard_state(title, step_no, body_html):
    """A static copy of the wizard modal in one step state."""
    m = modal
    m = m.replace('<span id="wzTitle" class="wizard-title"></span>',
                  f'<span class="wizard-title">{title}</span>')
    m = m.replace('<div id="wzSteps" class="wizard-steps muted"></div>',
                  f'<div class="wizard-steps muted">قدم {step_no}</div>')
    m = m.replace('<div id="wzBody" class="wizard-body"></div>',
                  f'<div class="wizard-body">{body_html}</div>')
    back_style = ' style="display:none"' if step_no == '۱' else ''
    m = m.replace('<button id="wzBackBtn" class="btn btn-sm" onclick="wzBack()">‹ برگشت</button>',
                  f'<button class="btn btn-sm"{back_style}>‹ برگشت</button>')
    m = m.replace('class="modal-bg"', 'class="modal-bg show" style="position:static;background:rgba(0,0,0,.45);padding:12px"')
    m = m.replace('onclick="if(event.target===this) closeWizard()"', '')
    m = m.replace('onclick="closeWizard()"', '')
    return m

def opt(label, sub=''):
    return (f'<button type="button" class="wz-opt"><span>{label}</span>'
            + (f'<span class="wz-sub">{sub}</span>' if sub else '') + '</button>')

action_body = (opt('🛒 خرید سرویس جدید', 'با حجم و مدت دلخواه')
               + opt('🔄 تمدید سرویس', 'تمدید سرویس فعلی یا با لینک')
               + opt('📦 خرید ترافیک', 'افزودن حجم به سرویس فعلی')
               + opt('🎁 تست رایگان', 'یک گیگ، یک ساعت، رایگان'))
traffic_body = (opt('🆔 سرویس اصلی', '📦 30 گیگ · باقی‌مانده 12 گیگ · ⏳ 1405-10-01')
                + opt('🆔 سرویس دوم', '📦 100 گیگ · باقی‌مانده 70 گیگ · ⏳ 1405-11-01')
                + opt('🔗 خرید ترافیک با لینک اشتراک', 'لینک را از برنامه کپی کنید'))
trafficpay_body = ('<div class="muted" style="font-size:12.5px">📦 30 گیگ · افزودن به سرویس فعلی (انقضا بدون تغییر)</div>'
            + opt('👛 کیف پول', 'پرداخت آنی از موجودی')
            + opt('💳 کارت‌به‌کارت', 'واریز و ارسال رسید')
            + opt('🪙 تتر (BEP20)', 'پرداخت با USDT'))
gb_body = ''.join(opt(f'{g} گیگ') for g in [10, 20, 30, 50, 100, 200])
gb_body += ('<div class="wz-custom"><label>📦 حجم دلخواه (گیگ):</label>'
            '<div class="wz-link-row"><input type="number" placeholder="مثلاً 75" />'
            '<button type="button" class="btn btn-primary">ادامه</button></div></div>')
months_body = ''.join(opt(f'{m} ماهه') for m in ['۱', '۲', '۳', '۶', '۱۲'])
months_body += ('<div class="wz-custom"><label>📅 روز دلخواه:</label>'
                '<div class="wz-link-row"><input type="number" min="30" max="720" placeholder="مثلاً ۴۵" />'
                '<button type="button" class="btn btn-primary">ادامه</button></div></div>')
pay_body = ('<div class="muted" style="font-size:12.5px">📦 75 گیگ · ⏳ ۴۵ روز</div>'
            + opt('👛 کیف پول', 'پرداخت آنی از موجودی')
            + opt('💳 کارت‌به‌کارت', 'واریز و ارسال رسید')
            + opt('🪙 تتر (BEP20)', 'پرداخت با USDT'))
renewinfo_body = ('<div class="stat-box wz-sub-info"><div>🆔 <bdi dir="ltr">u9</bdi></div>'
                  '<div>📦 ۷۰٫۳۵ گیگابایت باقی‌مانده از ۱۰۰ گیگابایت</div>'
                  '<div>📅 انقضا: 1405-10-11 11:06</div></div>'
                  '<div class="muted" style="font-size:12px">🔄 تمدید از صفر شروع می‌شود؛ ماندهٔ حجم و اعتبار قبلی به دورهٔ جدید منتقل نمی‌شود.</div>'
                  + opt('ادامه', ''))

page = f'''<!DOCTYPE html><html lang="fa" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>پیش‌نمایش «شروع کنید»</title><style>{style}</style></head>
<body style="max-width:480px;margin:0 auto;padding:12px">
<h2 style="font-size:15px;margin:4px 0 12px">پیش‌نمایش «شروع کنید» — داده‌ها نمایشی‌اند</h2>
{topbar}
{home}
<hr style="border-color:var(--border);margin:18px 0">
<h3 style="font-size:14px;margin:0 0 10px">قدم ۱ — چه کاری می‌خواهید انجام دهید؟</h3>
{wizard_state('چه کاری می‌خواهید انجام دهید؟', '۱', action_body)}
<h3 style="font-size:14px;margin:18px 0 10px">قدم ۲ — چه حجمی می‌خواهید؟ (پس از «خرید سرویس جدید»)</h3>
{wizard_state('چه حجمی می‌خواهید؟', '۲', gb_body)}
<h3 style="font-size:14px;margin:18px 0 10px">قدم ۳ — مدت اعتبار چقدر باشد؟ (حجم دلخواه و روز دلخواه فقط برای کاربران عادی است)</h3>
{wizard_state('مدت اعتبار چقدر باشد؟', '۳', months_body)}
<h3 style="font-size:14px;margin:18px 0 10px">قدم ۴ — چطور پرداخت می‌کنید؟ (پس از انتخاب ۷۵ گیگ و ۴۵ روز)</h3>
{wizard_state('چطور پرداخت می‌کنید؟', '۴', pay_body)}
<h3 style="font-size:14px;margin:18px 0 10px">خرید ترافیک — کدام سرویس؟ (پس از «خرید ترافیک»؛ فقط سرویس‌های فعال)</h3>
{wizard_state('به کدام سرویس ترافیک اضافه شود؟', '۲', traffic_body)}
<h3 style="font-size:14px;margin:18px 0 10px">خرید ترافیک — چطور پرداخت می‌کنید؟ (پس از انتخاب ۳۰ گیگ؛ بدون قدم مدت اعتبار)</h3>
{wizard_state('چطور پرداخت می‌کنید؟', '۳', trafficpay_body)}
<h3 style="font-size:14px;margin:18px 0 10px">تمدید با لینک — اطلاعات اشتراک (پس از وارد کردن لینک؛ تمدید از صفر است)</h3>
{wizard_state('اطلاعات اشتراک', '۴', renewinfo_body)}
<p class="muted" style="margin-top:16px">دکمه‌های مستقیم خانه (خرید / سرویس‌های من / تمدید) سر جایشان مانده‌اند؛
«شروع کنید» فقط یک راه اضافه است.</p>
</body></html>'''
OUT.write_text(page)
print('wrote', OUT)
