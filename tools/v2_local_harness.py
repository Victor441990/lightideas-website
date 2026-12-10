"""LaptopSeal 2.0, Phase 1 test page. Runs ONLY on your own laptop, in Paystack TEST mode.

    python tools/v2_local_harness.py

Then open  http://127.0.0.1:5091  in your browser and follow the numbered steps on the page.

Safety:
  * It asks for your Paystack TEST secret key (sk_test_...) with hidden input. Live keys are refused.
  * Nothing is saved. The database lives in memory and disappears when you close the window.
  * It only listens on this laptop (127.0.0.1). Nobody else can reach it.
  * It uses its own throwaway signing key, so it can never create a real LaptopSeal licence.
  * Emails are not sent. They are shown on the page, so you can see exactly what customers would receive.
"""
import datetime as dt
import getpass
import os
import secrets
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

from cryptography.fernet import Fernet                                            # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey   # noqa: E402
from flask import Flask, jsonify, request                                         # noqa: E402

PORT = 5091
LAPTOPS = {   # pretend laptops, so one real PC can play several customers' laptops
    'A': {'system_uuid': 'HARNESS-UUID-AAAA', 'board_serial': 'HARNESS-BOARD-AAAA', 'disk_serial': 'HARNESS-DISK-AAAA', 'cpu_id': 'HARNESS-CPU-AAAA', 'install_id': 'harness-install-aaaaaaaaaaaa'},
    'A-newssd': {'system_uuid': 'HARNESS-UUID-AAAA', 'board_serial': 'HARNESS-BOARD-AAAA', 'disk_serial': 'HARNESS-DISK-REPLACED', 'cpu_id': 'HARNESS-CPU-AAAA', 'install_id': 'harness-install-reinstalled-a'},
    'B': {'system_uuid': 'HARNESS-UUID-BBBB', 'board_serial': 'HARNESS-BOARD-BBBB', 'disk_serial': 'HARNESS-DISK-BBBB', 'cpu_id': 'HARNESS-CPU-BBBB', 'install_id': 'harness-install-bbbbbbbbbbbb'},
    'C': {'system_uuid': 'HARNESS-UUID-CCCC', 'board_serial': 'HARNESS-BOARD-CCCC', 'disk_serial': 'HARNESS-DISK-CCCC', 'cpu_id': 'HARNESS-CPU-CCCC', 'install_id': 'harness-install-cccccccccccc'},
    'cheap': {'system_uuid': 'To be filled by O.E.M.', 'board_serial': 'Default string', 'disk_serial': 'HARNESS-DISK-CHEAP', 'cpu_id': 'HARNESS-CPU-CHEAP', 'install_id': 'harness-install-cheapcheap'},
}


class PracticePaystack:
    """Stands in for Paystack when no test key is used (--practice): the payment link opens a small practice page."""

    def __init__(self, port):
        self.port, self.created, self.results = port, {}, {}

    def initialize(self, email, amount, reference, channels, metadata):
        self.created[reference] = {'email': email, 'amount': amount, 'metadata': metadata, 'channels': channels}
        return {'authorization_url': 'http://127.0.0.1:%d/practice/pay/%s' % (self.port, reference)}

    def verify(self, reference):
        return self.results.get(reference, {'status': 'abandoned', 'reference': reference})

    def charge_authorization(self, email, amount, code, reference, metadata):
        """A saved-card charge in practice mode: always approved (the test page can make it fail instead)."""
        self.results[reference] = {
            'status': 'success', 'reference': reference, 'amount': amount, 'currency': 'NGN', 'channel': 'card',
            'paid_at': dt.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%S.000Z'), 'metadata': metadata, 'customer': {'email': email},
            'authorization': {'authorization_code': code, 'reusable': True, 'last4': '4081', 'brand': 'visa'}}
        return {'status': 'success', 'reference': reference}

    def settle(self, reference, action):
        made = self.created.get(reference)
        if not made or reference in self.results:
            return False
        if action == 'pay':
            self.results[reference] = {
                'status': 'success', 'reference': reference, 'amount': made['amount'], 'currency': 'NGN',
                'channel': 'card' if 'card' in made['channels'] else 'bank_transfer',
                'paid_at': dt.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%S.000Z'), 'metadata': made['metadata'],
                'customer': {'email': made['email']},
                'authorization': {'authorization_code': 'AUTH_practice', 'reusable': 'card' in made['channels'],
                                  'last4': '4081', 'brand': 'visa'}}
        else:
            self.results[reference] = {'status': 'failed', 'reference': reference, 'gateway_response': 'Declined'}
        return True


PRACTICE_PAGE = ('<!doctype html><meta charset="utf-8"><title>Practice payment</title>'
                 '<body style="font:16px Segoe UI,Arial;max-width:420px;margin:40px auto;padding:0 16px">'
                 '<p style="background:#fff4d6;border:1px solid #e0b84a;border-radius:8px;padding:8px 12px"><b>PRACTICE ONLY.</b> '
                 'Not Paystack. No money moves.</p><h2>Pay N2,000</h2>'
                 '<form method="post" action="/practice/pay/__REF__/pay"><button style="width:100%;padding:12px;font-size:16px">Pay successfully</button></form><br>'
                 '<form method="post" action="/practice/pay/__REF__/decline"><button style="width:100%;padding:12px;font-size:16px">Card declined</button></form></body>')


def build_app(paystack, now_offset=None, public_key_file=None):
    """The test page plus the real v2 API on an in-memory database. `paystack` can be a fake for automatic tests.
    `public_key_file`: where to write the public half of this run's throwaway signing key, so a local copy of the
    desktop app (in its local test mode) can be told to trust it."""
    import mongomock
    os.environ['LAPTOPSEAL_LICENSING_MODE'] = 'v2'
    os.environ.setdefault('LAPTOPSEAL_V2_PEPPER', secrets.token_hex(16))
    os.environ.setdefault('LAPTOPSEAL_V2_CARD_KEY', Fernet.generate_key().decode())
    import laptopseal_v2 as v2
    import laptopseal_v2_api as api

    db = mongomock.MongoClient()['harness']
    key = Ed25519PrivateKey.generate()
    if public_key_file:
        from cryptography.hazmat.primitives import serialization
        with open(public_key_file, 'wb') as handle:
            handle.write(key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    offset = now_offset if now_offset is not None else {'days': 0.0}
    mail = []

    def now():
        return v2.utcnow() + dt.timedelta(days=offset['days'])

    trace = []          # what we sent Paystack and what it answered, for troubleshooting (nothing secret in it)
    last_seen = {}

    class TimeAwarePaystack:
        """Pretend-days-later testing: Paystack stamps real time, so we restamp it with the pretend time."""
        def initialize(self, email, amount, reference, channels, metadata):
            try:
                result = paystack.initialize(email, amount, reference, channels, metadata)
            except Exception as error:
                trace.append({'at': v2.iso(v2.utcnow()), 'what': 'We asked Paystack for a payment link and it REFUSED: ' + str(error)[:120], 'reference': reference})
                raise
            trace.append({'at': v2.iso(v2.utcnow()), 'reference': reference,
                          'what': 'Payment link created: %s, N%s, only %s, pretend days ahead: %s' % (email, amount // 100, '/'.join(channels), offset['days'])})
            return result

        def verify(self, reference):
            tx = dict(paystack.verify(reference))
            seen = (tx.get('status'), tx.get('gateway_response'))
            if last_seen.get(reference) != seen:
                last_seen[reference] = seen
                trace.append({'at': v2.iso(v2.utcnow()), 'reference': reference,
                              'what': 'Paystack says: status=%s, message="%s", channel=%s' % (tx.get('status'), tx.get('gateway_response'), tx.get('channel'))})
            if tx.get('status') == 'success' and offset['days']:
                tx['paid_at'] = now().isoformat() + 'Z'
            return tx

    def send(to, subject, html, text):
        mail.append({'at': v2.iso(now()), 'to': to, 'subject': subject, 'text': text})
        return True

    app = Flask(__name__)
    api.register_v2_api(app, lambda: db, send, paystack=TimeAwarePaystack(), signing_key_loader=lambda: key, now_fn=now)

    @app.route('/')
    def page():
        return PAGE.replace('__LAPTOPS__', ''.join('<option value="%s">Laptop %s</option>' % (k, k) for k in LAPTOPS))

    @app.route('/harness/laptop/<name>')
    def laptop(name):
        return jsonify(LAPTOPS[name])

    @app.route('/harness/state')
    def state():
        clock = now()
        accounts = []
        for account in db.lv2_accounts.find({}):
            laptops = v2.list_laptops(db, account['_id'])
            accounts.append({'name': account['name'], 'email': account['email'], 'phone': account['phone'], 'status': account['status'],
                             'access_until': v2.iso(account.get('access_until')), 'licence_valid_until': v2.iso(v2.licence_end(account)),
                             'auto_renew': account.get('auto_renew'), 'card': (account.get('card') or {}).get('last4'),
                             'laptops': len(laptops), 'flags': v2.account_flags(db, account, clock)})
        payments = [{'reference': p['reference'], 'channel': p.get('channel'), 'paid_at': v2.iso(p['paid_at']), 'period_end': v2.iso(p['period_end']), 'source': p['source']}
                    for p in db.lv2_payments.find({}).sort('paid_at', 1)]
        usage = db.lv2_usage.count_documents({})
        renewals = [{'cycle_end': v2.iso(r['cycle_end']), 'state': r['state'], 'next_at': v2.iso(r.get('next_at')),
                     'attempts': ['%s: %s' % (a['n'], a['status'] + (' (' + a['reason'] + ')' if a.get('reason') else '')) for a in r.get('attempts', [])]}
                    for r in db.lv2_renewals.find({}).sort('cycle_end', 1)]
        return jsonify({'now': v2.iso(clock), 'days_ahead': offset['days'], 'accounts': accounts, 'payments': payments, 'mail': mail[-12:],
                        'usage_events': usage, 'paystack_trace': trace[-14:], 'renewals': renewals,
                        'plan_ends': (v2.iso(db.lv2_accounts.find_one({}).get('access_until')) if db.lv2_accounts.find_one({}) else None)})

    import laptopseal_v2_scheduler as sched
    charge_plan = {'next': 'normal'}

    class ChargeControl:
        """Lets the test page decide what the NEXT saved-card charge does, so declines and retries can be seen."""
        def initialize(self, *args):
            return TimeAwarePaystack().initialize(*args)

        def verify(self, reference):
            return TimeAwarePaystack().verify(reference)

        def charge_authorization(self, email, amount, code, reference, metadata):
            mode, charge_plan['next'] = charge_plan['next'], 'normal'
            trace.append({'at': v2.iso(v2.utcnow()), 'reference': reference, 'what': 'Saved card charged by the renewal timer (test page chose: %s)' % mode})
            if mode == 'decline':
                return {'status': 'failed', 'gateway_response': 'Insufficient Funds'}
            if mode == 'otp':
                return {'status': 'send_otp'}
            if mode == 'lost':
                raise OSError('pretend the connection dropped before we heard back')
            return paystack.charge_authorization(email, amount, code, reference, metadata)

    def renewal_link(account, when):
        reference, _secret = v2.new_intent(db, account, 'transfer', when)
        return paystack.initialize(account['email'], v2.PRICE_KOBO, reference, ['bank_transfer', 'bank', 'ussd'],
                                   {'product': 'laptopseal_v2', 'account_id': account['_id']})['authorization_url']

    @app.route('/harness/run-renewals', methods=['POST'])
    def run_renewals_now():
        """What the outside timer does every few minutes in real life: charge cards that are due, send reminders."""
        charge_plan['next'] = (request.get_json(silent=True) or {}).get('next', 'normal')
        summary = sched.run_renewals(db, ChargeControl(), send, now(), charging_enabled=True, make_link=renewal_link)
        return jsonify(summary)

    @app.route('/harness/set-plan-end', methods=['POST'])
    def set_plan_end():
        """Test only: make the (only) account's plan end N seconds from now on the REAL clock, with no time travel. Lets a real
        laptop watch a renewal happen live."""
        seconds = float((request.get_json(silent=True) or {}).get('seconds') or 0)
        end = now() + dt.timedelta(seconds=seconds)
        for payment in db.lv2_payments.find({'status': 'paid'}):
            db.lv2_payments.update_one({'_id': payment['_id']}, {'$set': {'period_end': end}})
        for account in db.lv2_accounts.find({}):
            db.lv2_accounts.update_one({'_id': account['_id']}, {'$set': {'access_until': v2.access_until(db, account['_id'])}})
        return jsonify({'success': True, 'plan_ends': v2.iso(end)})

    @app.route('/harness/time', methods=['POST'])
    def set_time():
        offset['days'] = float((request.get_json(silent=True) or {}).get('days') or 0)
        return jsonify({'success': True, 'now': v2.iso(now())})

    @app.route('/harness/check-licence', methods=['POST'])
    def check_licence():
        """What the laptop itself would decide, offline, at the pretend time."""
        data = request.get_json(silent=True) or {}
        payload = v2.verify_licence(data.get('licence') or {}, key.public_key(), now(), data.get('laptop_id'))
        return jsonify({'works': bool(payload), 'valid_until': (payload or {}).get('valid_until')})

    @app.route('/harness/blocks')
    def blocks_view():
        """Test only: every payment with its places, and every laptop with the payment it is tied to."""
        payments = [{'reference': p['reference'], 'status': p.get('status'), 'places': p.get('places'), 'places_used': p.get('places_used', 0),
                     'period_end': v2.iso(p['period_end'])} for p in db.lv2_payments.find({}).sort('paid_at', 1)]
        laptops = [{'id': d['_id'], 'label': d.get('label'), 'block': d.get('block'), 'locked': bool(d.get('locked_at')),
                    'removed': bool(d.get('removed_at'))} for d in db.lv2_laptops.find({}).sort('first_seen', 1)]
        return jsonify({'payments': payments, 'laptops': laptops})

    @app.route('/harness/reverse', methods=['POST'])
    def reverse_now():
        reference = (request.get_json(silent=True) or {}).get('reference')
        return jsonify({'success': v2.reverse_payment(db, reference, now(), 'test page') is not None})

    @app.route('/harness/restore', methods=['POST'])
    def restore_now():
        reference = (request.get_json(silent=True) or {}).get('reference')
        return jsonify({'success': v2.unreverse_payment(db, reference, now()) is not None})

    @app.route('/harness/set-places-used', methods=['POST'])
    def set_places_used():
        """Test only: pretend every running payment has already used N of its places (to try the limit without 50 laptops)."""
        used = int((request.get_json(silent=True) or {}).get('used') or 0)
        db.lv2_payments.update_many({'status': 'paid'}, {'$set': {'places_used': used}})
        return jsonify({'success': True})

    @app.route('/harness/usage', methods=['POST'])
    def usage():
        return jsonify({'success': True})

    if isinstance(paystack, PracticePaystack):
        @app.route('/practice/pay/<reference>')
        def practice_page(reference):
            if reference not in paystack.created:
                return 'Unknown practice payment', 404
            return PRACTICE_PAGE.replace('__REF__', reference)

        @app.route('/practice/pay/<reference>/<action>', methods=['POST'])
        def practice_action(reference, action):
            if action not in ('pay', 'decline') or not paystack.settle(reference, action):
                return 'Nothing to do', 400
            return '<!doctype html><meta charset="utf-8"><body style="font:16px Segoe UI;text-align:center;padding:50px"><h2>%s</h2><p>You can close this tab.</p></body>' % (
                'Payment successful (practice)' if action == 'pay' else 'Card declined (practice)')

    return app


PAGE = r"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>LaptopSeal 2.0 test page</title>
<style>
 body{font:15px/1.45 system-ui,Segoe UI,Arial;margin:0;background:#f4f6f8;color:#1c2630}
 header{background:#0b3d63;color:#fff;padding:14px 20px} header b{font-size:18px}
 main{max-width:1000px;margin:0 auto;padding:16px;display:grid;gap:14px}
 section{background:#fff;border-radius:10px;padding:14px 16px;box-shadow:0 1px 3px #0002}
 h2{margin:0 0 8px;font-size:16px} label{display:block;margin:6px 0 2px;font-size:13px;color:#456}
 input,select,button{font:inherit;padding:7px 9px;border:1px solid #9ab;border-radius:6px} input{width:230px}
 button{background:#0b6bb0;color:#fff;border:0;cursor:pointer;margin:8px 6px 0 0} button.alt{background:#566}
 .row{display:flex;flex-wrap:wrap;gap:12px} .ok{color:#0a7a2f;font-weight:600} .bad{color:#b3261e;font-weight:600}
 pre{background:#0e1722;color:#cfe3f5;padding:10px;border-radius:8px;overflow:auto;max-height:230px;font-size:12px;white-space:pre-wrap}
 table{border-collapse:collapse;width:100%;font-size:13px} td,th{border-bottom:1px solid #dde;padding:5px;text-align:left}
 .note{color:#567;font-size:13px}
</style>
<header><b>LaptopSeal 2.0 — test page</b> &nbsp; <span id="clock"></span></header>
<main>
<section><h2>Step 1 — Create an account and pay ₦2,000 (test money)</h2>
 <div class="row"><div><label>Name</label><input id="su_name" value="Test Customer"></div>
 <div><label>Email</label><input id="su_email" value="test.customer@example.com"></div>
 <div><label>Phone</label><input id="su_phone" value="08031234567"></div>
 <div><label>5-digit code (type it once here)</label><input id="su_pin" value="48213" maxlength="5"></div>
 <div><label>Pay by</label><select id="su_channel"><option value="card">Card (renews automatically)</option><option value="transfer">Bank transfer (you renew each month)</option></select></div>
 <div><label>This is which laptop?</label><select id="su_laptop">__LAPTOPS__</select></div></div>
 <button onclick="signup()">Create account and pay</button>
 <div id="su_out" class="note"></div></section>

<section><h2>Step 2 — Sign in on another laptop</h2>
 <div class="row"><div><label>Email or phone</label><input id="si_id" value="test.customer@example.com"></div>
 <div><label>5-digit code</label><input id="si_pin" value="48213" maxlength="5"></div>
 <div><label>Which laptop?</label><select id="si_laptop">__LAPTOPS__</select></div></div>
 <button onclick="signin()">Sign in</button> <span class="note">Try a wrong code 5 times to see the lock. Try "Laptop A-newssd" after Laptop A to see a swapped part still recognised.</span>
 <div id="si_out" class="note"></div></section>

<section><h2>Step 3 — My Account (uses the licence from the last sign-in or payment)</h2>
 <button onclick="account()">Show my account</button>
 <button class="alt" onclick="checkLicence()">Would the licence work offline right now?</button>
 <button class="alt" onclick="refresh()">Refresh licence</button>
 <div id="ac_out"></div>
 <div class="row"><div><label>Code (to confirm changes)</label><input id="ac_pin" value="48213" maxlength="5"></div>
 <div><label>New code</label><input id="ac_new" value="90817" maxlength="5"></div></div>
 <button class="alt" onclick="changePin()">Change my code</button>
 <button class="alt" onclick="autoRenew(false)">Turn auto-renew off</button>
 <button class="alt" onclick="autoRenew(true)">Turn auto-renew on</button>
 <button class="alt" onclick="forgot()">Forgot my code (email)</button>
 <div class="row"><div><label>Reset code from the email below</label><input id="fg_code" maxlength="6"></div></div>
 <button class="alt" onclick="confirmReset()">Use reset code and set the new code above</button>
 <div id="ac_msg" class="note"></div></section>

<section><h2>Step 4 — Time travel and renewal</h2>
 <div class="row"><div><label>Pretend it is this many days later</label><input id="tt_days" value="0"></div></div>
 <button onclick="setTime()">Set</button><button class="alt" onclick="setTime(31)">+31 days (plan ended)</button><button class="alt" onclick="setTime(15)">+15 days</button><button class="alt" onclick="setTime(0)">Back to now</button>
 <div class="row"><div><label>Pay again by</label><select id="rn_channel"><option value="card">Card</option><option value="transfer">Bank transfer</option></select></div></div>
 <button onclick="renew()">Pay for another 30 days</button>
 <div id="rn_out" class="note"></div></section>

<section><h2>Step 5 — Automatic renewal (the renewal timer)</h2>
 <div class="note">In real life an outside timer wakes the website every few minutes. Here you press the button yourself. Card customers are charged when their 30 days end, and retried at +2, +6, +12 and +24 hours if it fails. Bank-transfer customers get reminders at 5, 3 and 1 days and on the day, each with a payment link. Reminders and receipts appear in the emails box below.</div>
 <div class="row"><div><label>What should the NEXT saved-card charge do?</label><select id="rt_next"><option value="normal">Succeed</option><option value="decline">Be declined (insufficient funds)</option><option value="otp">Need the bank to approve it</option><option value="lost">Lose the reply (connection drops)</option></select></div></div>
 <button onclick="jumpToEnd(0)">Jump to the moment the plan ends</button><button class="alt" onclick="jumpToEnd(2)">+2 hours</button><button class="alt" onclick="jumpToEnd(6)">+6 hours</button><button class="alt" onclick="jumpToEnd(12)">+12 hours</button><button class="alt" onclick="jumpToEnd(24)">+24 hours</button><button class="alt" onclick="jumpToEnd(-72)">3 days before the end</button>
 <br><button onclick="runTimer()">&#9654; Run the renewal timer now</button>
 <div id="rt_out" class="note"></div><div id="renewals" class="note"></div></section>

<section><h2>What the server holds (what you will see on the dashboard)</h2><div id="state"></div></section>
<section><h2>What Paystack said (for troubleshooting)</h2><div id="trace" class="note"></div></section>
<section><h2>Emails that would have been sent</h2><div id="mail" class="note"></div></section>
<section><h2>Last response (technical)</h2><pre id="raw">–</pre></section>
</main>
<script>
const $=id=>document.getElementById(id); let licence=null, laptopId=null, lastLaptop='A', poll=null;
async function api(path,body){const r=await fetch('/api/v2/'+path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});
 const j=await r.json().catch(()=>({})); $('raw').textContent=path+'  ->  HTTP '+r.status+'\n'+JSON.stringify(j,null,2).replace(/"signature": "[^"]+"/,'"signature": "…"'); return [r.status,j];}
async function comps(sel){const n=$(sel).value; lastLaptop=n; return (await fetch('/harness/laptop/'+n)).json();}
function say(id,text,cls){$(id).innerHTML='<span class="'+(cls||'')+'">'+text+'</span>';}
async function signup(){say('su_out','Starting…'); const [s,j]=await api('signup/start',{name:$('su_name').value,email:$('su_email').value,phone:$('su_phone').value,pin:$('su_pin').value,device:'harness-page-device-0000',channel:$('su_channel').value});
 if(!j.success){say('su_out',j.error||'Could not start','bad');return;}
 window.open(j.authorization_url,'_blank'); say('su_out','Paystack opened in a new tab. Pay with a test card. This page unlocks by itself afterwards… <br>'+j.auto_renew_note);
 const components=await comps('su_laptop'); clearInterval(poll); let tries=0;
 poll=setInterval(async()=>{ if(++tries>300){clearInterval(poll);say('su_out','Gave up waiting after 15 minutes','bad');return;}
  const [st,r]=await api('payment/status',{reference:j.reference,poll_secret:j.poll_secret,components,label:'Laptop '+lastLaptop});
  if(r.state==='paid'){clearInterval(poll);licence=r.licence;laptopId=r.laptop_id;say('su_out','PAID — unlocked. Plan runs to '+r.account.access_until+(r.account.auto_renew?' (renews automatically, card ending '+r.account.card_last4+')':' (bank transfer — you must renew)'),'ok');refreshState();}
  else if(r.state==='failed'){clearInterval(poll);say('su_out','Payment failed. Nothing was unlocked. You can try again.','bad');}},3000);}
async function signin(){const components=await comps('si_laptop'); const [s,j]=await api('signin',{identifier:$('si_id').value,pin:$('si_pin').value,components,label:'Laptop '+lastLaptop});
 if(j.success){licence=j.licence;laptopId=j.laptop_id;say('si_out','Signed in on Laptop '+lastLaptop+'. Licence valid until '+j.account.licence_valid_until,'ok');}else say('si_out',(j.error||'Failed')+' ('+s+')','bad'); refreshState();}
async function account(){if(!licence){say('ac_msg','Sign in or pay first.','bad');return;} const [s,j]=await api('account',{licence});
 if(!j.success){say('ac_msg',j.error,'bad');return;} let h='<p><b>'+j.name+'</b> — '+j.email+' — plan to '+j.access_until+' — auto-renew '+(j.auto_renew?'ON (card '+j.card_last4+')':'OFF')+' — '+j.laptops.length+' of '+j.max_laptops+' laptops</p><table><tr><th>Laptop</th><th>First seen</th><th>Last seen</th><th></th></tr>';
 j.laptops.forEach(l=>h+='<tr><td>'+l.label+(l.this_laptop?' (this one)':'')+'</td><td>'+l.first_seen+'</td><td>'+l.last_seen+'</td><td><button class="alt" onclick="removeLaptop(\''+l.id+'\')">Remove</button></td></tr>'); $('ac_out').innerHTML=h+'</table>';}
async function removeLaptop(id){const [s,j]=await api('account/laptops/remove',{licence,pin:$('ac_pin').value,laptop_id:id}); say('ac_msg',j.success?'Removed.':j.error,j.success?'ok':'bad'); account(); refreshState();}
async function changePin(){const [s,j]=await api('account/pin/change',{licence,pin:$('ac_pin').value,new_pin:$('ac_new').value}); say('ac_msg',j.success?'Code changed.':j.error,j.success?'ok':'bad');}
async function autoRenew(on){const [s,j]=await api('account/autorenew',{licence,pin:$('ac_pin').value,enabled:on}); say('ac_msg',j.success?'Auto-renew is now '+(j.auto_renew?'ON':'OFF'):j.error,j.success?'ok':'bad'); refreshState();}
async function refresh(){const components=await fetch('/harness/laptop/'+lastLaptop).then(r=>r.json()); const [s,j]=await api('licence/refresh',{licence,components}); if(j.success){licence=j.licence;say('ac_msg','Licence refreshed, valid until '+j.account.licence_valid_until,'ok');}else say('ac_msg',j.error,'bad');}
async function checkLicence(){const r=await fetch('/harness/check-licence',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({licence,laptop_id:laptopId})}).then(r=>r.json()); say('ac_msg',r.works?'YES — the laptop would run, offline, until '+r.valid_until:'NO — the laptop would be locked right now.',r.works?'ok':'bad');}
async function forgot(){await api('pin/reset/start',{identifier:$('si_id').value}); say('ac_msg','Asked. Look at the emails section below for the reset code.','ok'); refreshState();}
async function confirmReset(){const [s,j]=await api('pin/reset/confirm',{identifier:$('si_id').value,code:$('fg_code').value,new_pin:$('ac_new').value}); say('ac_msg',j.success?'Code reset. Sign in with the new code.':j.error,j.success?'ok':'bad');}
async function jumpToEnd(hours){const s=await fetch('/harness/state').then(r=>r.json()); if(!s.plan_ends){$('rt_out').textContent='Create an account and pay first.';return;}
 const days=(Date.parse(s.plan_ends)-Date.now())/86400000+hours/24+0.0007; $('tt_days').value=days.toFixed(5); await setTime(); $('rt_out').textContent='Pretend time moved to '+hours+' hour(s) after the plan end. Now press "Run the renewal timer".';}
async function runTimer(){const r=await fetch('/harness/run-renewals',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({next:$('rt_next').value})}).then(r=>r.json());
 $('rt_out').textContent='Timer ran: charged '+r.charged+', failed '+r.failed+', gave up '+r.gave_up+', unclear '+r.unclear+', reminders sent '+r.reminders+'.'; refreshState();}
async function setTime(d){if(d!==undefined)$('tt_days').value=d; await fetch('/harness/time',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({days:$('tt_days').value})}); refreshState();}
async function renew(){const [s,j]=await api('pay/renew',{identifier:$('si_id').value,pin:$('si_pin').value,channel:$('rn_channel').value}); if(!j.success){say('rn_out',j.error,'bad');return;}
 window.open(j.authorization_url,'_blank'); say('rn_out','Paystack opened. Pay with a test card; this page will pick it up…'); const components=await fetch('/harness/laptop/'+lastLaptop).then(r=>r.json()); clearInterval(poll); let tries=0;
 poll=setInterval(async()=>{ if(++tries>300){clearInterval(poll);return;} const [st,r]=await api('payment/status',{reference:j.reference,poll_secret:j.poll_secret,components,label:'Laptop '+lastLaptop});
  if(r.state==='paid'){clearInterval(poll);licence=r.licence;laptopId=r.laptop_id;say('rn_out','PAID. Plan now runs to '+r.account.access_until,'ok');refreshState();} else if(r.state==='failed'){clearInterval(poll);say('rn_out','Payment failed.','bad');}},3000);}
async function refreshState(){const s=await fetch('/harness/state').then(r=>r.json());
 $('renewals').innerHTML=s.renewals.length?'<table><tr><th>Period that ended</th><th>State</th><th>Next try</th><th>Tries</th></tr>'+s.renewals.map(r=>'<tr><td>'+r.cycle_end+'</td><td>'+r.state+'</td><td>'+(r.next_at||'')+'</td><td>'+r.attempts.join('<br>')+'</td></tr>').join('')+'</table>':''; $('clock').textContent='Pretend time: '+s.now+(s.days_ahead?'  (+'+s.days_ahead+' days)':'');
 let h='<table><tr><th>Account</th><th>Status</th><th>Plan ends</th><th>Laptop licences end</th><th>Auto-renew</th><th>Laptops</th><th>Flags</th></tr>';
 s.accounts.forEach(a=>h+='<tr><td>'+a.name+'<br>'+a.email+'</td><td>'+a.status+'</td><td>'+(a.access_until||'–')+'</td><td>'+(a.licence_valid_until||'–')+'</td><td>'+(a.auto_renew?'ON ('+a.card+')':'off')+'</td><td>'+a.laptops+'</td><td>'+(a.flags.join(', ')||'–')+'</td></tr>');
 h+='</table><br><table><tr><th>Payment</th><th>How</th><th>Paid</th><th>This payment\'s 30 days end</th><th>Type</th></tr>';
 s.payments.forEach(p=>h+='<tr><td>'+p.reference+'</td><td>'+p.channel+'</td><td>'+p.paid_at+'</td><td>'+p.period_end+'</td><td>'+p.source+'</td></tr>'); $('state').innerHTML=h+'</table>';
 $('trace').innerHTML=s.paystack_trace.length?'<table><tr><th>Time</th><th>Payment</th><th>What happened</th></tr>'+s.paystack_trace.map(t=>'<tr><td>'+t.at+'</td><td>'+t.reference+'</td><td>'+t.what+'</td></tr>').join('')+'</table>':'Nothing yet.';
 $('mail').innerHTML=s.mail.length?s.mail.map(m=>'<p><b>'+m.subject+'</b> → '+m.to+'<br>'+m.text.replace(/\n/g,'<br>')+'</p>').join(''):'None yet.';}
refreshState(); setInterval(refreshState,5000);
</script>"""


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description='LaptopSeal 2.0 local test server (Paystack TEST mode only).')
    parser.add_argument('--port', type=int, default=PORT)
    parser.add_argument('--public-key-file', help='write this run\'s public signing key here (for the desktop app\'s test mode)')
    parser.add_argument('--practice', action='store_true', help='no Paystack and no key: payments use a practice page')
    parser.add_argument('--key-from-env', action='store_true', help='take the test key from PAYSTACK_TEST_SECRET_KEY instead of asking')
    args = parser.parse_args(argv)
    print(__doc__)
    import laptopseal_v2_api as api
    if args.practice:
        paystack = PracticePaystack(args.port)
        print('PRACTICE MODE: no Paystack, no key, no money.')
    else:
        key = (os.environ.get('PAYSTACK_TEST_SECRET_KEY', '') if args.key_from_env
               else getpass.getpass('Paste your Paystack TEST secret key (hidden as you type): ')).strip()
        if key.startswith('sk_live_'):
            raise SystemExit('That is a LIVE key. Stopped. Use the TEST key only.')
        if not key.startswith('sk_test_'):
            raise SystemExit('That does not look like a test secret key (sk_test_...). Stopped.')
        os.environ['PAYSTACK_SECRET_KEY'] = key
        os.environ.pop('PAYSTACK_TEST_SECRET_KEY', None)
        paystack = api.PaystackClient()
    app = build_app(paystack, public_key_file=args.public_key_file)
    print('\nReady. Open this in your browser:  http://127.0.0.1:%d\nTo stop it, press Ctrl+C in this window.\n' % args.port, flush=True)
    app.run(host='127.0.0.1', port=args.port, debug=False, use_reloader=False, threaded=True)


if __name__ == '__main__':
    main()
