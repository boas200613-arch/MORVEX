import os, re, json, sqlite3, secrets, hashlib, hmac
from datetime import datetime, timedelta
from functools import wraps
from threading import RLock
from flask import Flask, render_template_string, request, jsonify, session
from flask_socketio import SocketIO, emit, join_room, leave_room

APP_NAME = 'MORVEX'
PORT = int(os.environ.get('PORT', '5000'))
DB_PATH = os.environ.get('MORVEX_DB_PATH', os.path.join('instance', 'morvex.sqlite3'))
MAX_HISTORY = 200

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ.get('MORVEX_SECRET_KEY') or secrets.token_hex(32),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=os.environ.get('RENDER') is not None,
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
)
socketio = SocketIO(app, async_mode='threading', cors_allowed_origins=None)
lock = RLock()
connected = {}  # sid -> {user_id, room}

MORSE = {
'A':'.-','B':'-...','C':'-.-.','D':'-..','E':'.','F':'..-.','G':'--.','H':'....','I':'..','J':'.---','K':'-.-','L':'.-..','M':'--','N':'-.','O':'---','P':'.--.','Q':'--.-','R':'.-.','S':'...','T':'-','U':'..-','V':'...-','W':'.--','X':'-..-','Y':'-.--','Z':'--..',
'0':'-----','1':'.----','2':'..---','3':'...--','4':'....-','5':'.....','6':'-....','7':'--...','8':'---..','9':'----.','.' :'.-.-.-',',':'--..--','?':'..--..',"'":'.----.','!':'-.-.--','/':'-..-.','(':'-.--.',')':'-.--.-','&':'.-... ',':':'---...',';':'-.-.-.','=':'-...-','+':'.-.-.','-':'-....-','_':'..--.-','"':'.-..-.','$':'...-..-','@':'.--.-.'}
MORSE = {k:v.strip() for k,v in MORSE.items()}
REVERSE_MORSE = {v:k for k,v in MORSE.items()}

def now(): return datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
def db():
    os.makedirs(os.path.dirname(DB_PATH) or '.', exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA foreign_keys=ON')
    return con


def init_db():
    with db() as con:
        con.executescript("""
            CREATE TABLE IF NOT EXISTS users(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                callsign TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                profile_url TEXT DEFAULT '',
                status TEXT DEFAULT 'Online',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS rooms(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                owner_id INTEGER NOT NULL,
                code_hash TEXT NOT NULL,
                invite_only INTEGER NOT NULL DEFAULT 0,
                invite_token TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(owner_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS messages(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_id INTEGER NOT NULL,
                user_id INTEGER,
                callsign TEXT NOT NULL,
                text TEXT NOT NULL,
                morse TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                FOREIGN KEY(room_id) REFERENCES rooms(id)
            );

            CREATE INDEX IF NOT EXISTS idx_messages_room
            ON messages(room_id, id);

            CREATE TABLE IF NOT EXISTS app_settings(
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
        """)

init_db()
def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode(), salt, 310000)
    return salt.hex() + '$' + digest.hex()
def verify_password(password, stored):
    try:
        salt_hex, digest_hex = stored.split('$', 1)
        test = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt_hex), 310000).hex()
        return hmac.compare_digest(test, digest_hex)
    except Exception: return False
def hash_code(code):
    return hashlib.sha256(code.encode()).hexdigest()


OWNER_CALLSIGN = "OW12NER"
FIXED_CHANNELS = ["CH1", "CH2", "CH3", "CH4", "CH5"]

def get_custom_channel():
    with db() as con:
        row = con.execute(
            "SELECT value FROM app_settings WHERE key='custom_channel'"
        ).fetchone()

        if row:
            return row["value"]

        con.execute(
            "INSERT INTO app_settings(key,value) VALUES('custom_channel','CUSTOM')"
        )
        return "CUSTOM"



def ensure_channels():
    with db() as con:
        owner = con.execute(
            "SELECT id FROM users WHERE callsign=?",
            (OWNER_CALLSIGN,)
        ).fetchone()

        if not owner:
            return

        row = con.execute(
            "SELECT value FROM app_settings WHERE key='custom_channel'"
        ).fetchone()

        if row:
            custom = row["value"]
        else:
            custom = "CUSTOM"
            con.execute(
                "INSERT INTO app_settings(key,value) VALUES('custom_channel',?)",
                (custom,)
            )

        for name in FIXED_CHANNELS + [custom]:
            con.execute(
                """INSERT OR IGNORE INTO rooms
                (name,owner_id,code_hash,invite_only,invite_token,created_at)
                VALUES(?,?,?,?,?,?)""",
                (
                    name,
                    owner["id"],
                    hash_code("MORVEX_FIXED_CHANNEL"),
                    0,
                    secrets.token_urlsafe(12),
                    now()
                )
            )
ensure_channels()
def is_owner(user):
    return bool(user and user["callsign"] == OWNER_CALLSIGN)
def text_to_morse(value):
    return ' / '.join(' '.join(MORSE[c] for c in word if c in MORSE) for word in value.upper().split())
def morse_to_text(code):
    words=[]
    for word in code.strip().split('/'):
        decoded=''.join(REVERSE_MORSE.get(x,'') for x in word.strip().split())
        if decoded: words.append(decoded)
    return ' '.join(words)
def valid_callsign(value): return bool(re.fullmatch(r'[A-Z0-9]{3,10}', value))
def current_user():
    uid=session.get('user_id')
    if not uid: return None
    with db() as con: row=con.execute('SELECT id,callsign,profile_url,status FROM users WHERE id=?',(uid,)).fetchone()
    return dict(row) if row else None
def login_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not current_user(): return jsonify({'ok':False,'error':'Please log in first.'}), 401
        return fn(*args, **kwargs)
    return wrapped

def room_by_name(name):
    with db() as con: row=con.execute('SELECT * FROM rooms WHERE name=?',(name,)).fetchone()
    return dict(row) if row else None
def members_for(room_name):
    result=[]
    for item in connected.values():
        if item.get('room') == room_name:
            with db() as con: u=con.execute('SELECT callsign,profile_url,status FROM users WHERE id=?',(item['user_id'],)).fetchone()
            if u: result.append(dict(u))
    return sorted(result,key=lambda x:x['callsign'])
def broadcast_members(room_name): socketio.emit('members_update', members_for(room_name), to=room_name)
def leave_current(sid):
    info=connected.pop(sid,None)
    if not info: return
    old=info.get('room')
    if old:
        leave_room(old)
        socketio.emit('system_message',{'text':'A user left the room.','time':datetime.utcnow().strftime('%H:%M')},to=old)
        broadcast_members(old)

HTML = r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>MORVEX</title><script src="https://cdn.socket.io/4.8.1/socket.io.min.js"></script><style>
:root{--bg:#080d16;--panel:#101827;--panel2:#0c1421;--line:#253248;--text:#e8edf5;--muted:#8da0b8;--blue:#67b7ff;--accent:#2389e5;--bubble:#142238}*{box-sizing:border-box}html,body{margin:0;width:100%;height:100%;overflow:hidden;background:var(--bg);color:var(--text);font-family:Arial,sans-serif}button,input,select{font:inherit}button{cursor:pointer}#app{height:100%;display:flex;flex-direction:column}header{height:62px;flex-shrink:0;background:var(--panel);border-bottom:1px solid var(--line);display:flex;align-items:center;justify-content:space-between;padding:0 22px}.logo{font-size:23px;font-weight:800;letter-spacing:4px;color:var(--blue)}.header-right{display:flex;gap:12px;align-items:center;color:var(--muted);font-size:12px}main{flex:1;min-height:0;display:flex;justify-content:center;padding:14px}.panel{width:100%;max-width:1150px;min-height:0;background:var(--panel);border:1px solid var(--line);border-radius:14px;overflow:hidden}#auth{max-width:460px;align-self:center;height:auto;max-height:100%;padding:24px;overflow:auto}h1{font-size:24px;margin:0 0 8px}.sub{color:var(--muted);font-size:13px;line-height:1.5;margin-bottom:20px}.label{color:var(--blue);font-size:11px;font-weight:bold;letter-spacing:1.3px;margin:15px 0 7px}input,select{width:100%;height:41px;background:var(--bg);border:1px solid #2b3a50;border-radius:8px;padding:0 11px;color:white;outline:none;margin-bottom:8px}input:focus,select:focus{border-color:var(--accent)}input::placeholder{color:#66768c}.btn{border:0;border-radius:8px;background:var(--accent);color:white;font-weight:bold;padding:11px 14px}.btn:hover{filter:brightness(1.1)}.btn.full{width:100%;margin-top:4px}.secondary{background:#1b293d;border:1px solid #344861;color:#dce9f7;border-radius:8px;padding:9px 11px}.danger{background:#51272d;border:1px solid #85424a;color:#ffe0e0}.error{color:#ff8585;font-size:12px;min-height:18px;margin-top:8px}.tabs{display:flex;gap:7px;margin:12px 0}.tabs button{flex:1}.hidden{display:none!important}#chatPanel{display:none;height:100%;grid-template-columns:220px minmax(0,1fr)}.sidebar{background:var(--panel2);border-right:1px solid var(--line);padding:15px;display:flex;flex-direction:column;gap:10px;min-height:0;overflow:auto}.tiny{font-size:10px;color:var(--muted);letter-spacing:1px}.roomname{font-size:18px;font-weight:bold;overflow-wrap:anywhere}.memberlist{display:flex;flex-direction:column;gap:9px;overflow:auto}.member{font-size:12px;overflow-wrap:anywhere}.member:before{content:'●';color:#4bd49a;margin-right:7px}.chatmain{min-width:0;min-height:0;padding:14px;display:flex;flex-direction:column;gap:10px}.topbar{display:flex;justify-content:space-between;align-items:center;gap:8px}.topbar strong{font-size:17px}#unread{color:#f0bd63;font-size:11px}.messages{flex:1;min-height:0;overflow:auto;background:var(--bg);border:1px solid var(--line);border-radius:9px;padding:11px;display:flex;flex-direction:column;gap:9px}.message{background:var(--bubble);padding:9px 10px;border-radius:8px;overflow-wrap:anywhere}.mhead{display:flex;justify-content:space-between;gap:10px;margin-bottom:5px}.mname{color:var(--blue);font-size:12px;font-weight:bold}.mtime{color:#72839a;font-size:10px}.mtext{font-size:14px;white-space:pre-wrap;line-height:1.4}.mmorse{font:12px monospace;color:#91b8dc;margin-top:5px}.msgtools{display:flex;justify-content:flex-end;margin-top:6px}.msgtools button{font-size:10px;padding:4px 7px}.system{text-align:center;color:var(--muted);font-size:11px}.composer{display:flex;gap:7px}.composer input{margin:0;flex:1;min-width:0}.morsebox{background:var(--panel2);border:1px solid var(--line);border-radius:9px;padding:10px;flex-shrink:0}.morsehead{display:flex;justify-content:space-between;gap:8px;color:var(--muted);font-size:11px;margin-bottom:7px}.preview{min-height:23px;color:var(--blue);font:14px monospace;overflow-wrap:anywhere;margin-bottom:8px}.controls{display:flex;gap:7px}.controls button{min-height:40px}.key{flex:1;background:#183b5b;border:1px solid #327bb5;color:white;border-radius:8px;font-weight:bold;touch-action:none;user-select:none}.key.active{background:var(--accent)}.smallnote{color:#71849d;font-size:10px;margin-top:7px}.modal{position:fixed;inset:0;background:#000a;display:flex;align-items:center;justify-content:center;padding:15px;z-index:5}.modalbox{width:min(560px,100%);max-height:90vh;overflow:auto;background:var(--panel);border:1px solid var(--line);border-radius:13px;padding:20px}.modalbox h2{margin:0 0 12px}.grid2{display:grid;grid-template-columns:1fr 1fr;gap:9px}.check{display:flex;align-items:center;gap:8px;color:#cbd7e5;font-size:12px;margin:8px 0}.check input{width:auto;height:auto;margin:0}.avatar{width:27px;height:27px;border-radius:50%;object-fit:cover;vertical-align:middle;background:#24354b}@media(max-width:700px){header{height:52px;padding:0 12px}.logo{font-size:19px}main{padding:6px}#chatPanel{grid-template-columns:108px minmax(0,1fr)}.sidebar{padding:8px;gap:8px}.roomname{font-size:13px}.chatmain{padding:7px;gap:7px}.topbar strong{font-size:14px}.secondary{font-size:10px;padding:7px}.controls{flex-wrap:wrap}.key{min-width:100%}.composer button{padding:8px}.grid2{grid-template-columns:1fr}}
</style></head><body><div id="app"><header><div class="logo">MORVEX</div><div class="header-right"><span>MORSE COMMUNICATION NETWORK</span><button id="settingsTop" class="secondary hidden" onclick="openSettings()">SETTINGS</button><button id="accountTop" class="secondary hidden" onclick="openAccount()">ACCOUNT</button></div></header><main>
<section id="auth" class="panel"><h1>Welcome to MORVEX</h1><p class="sub">Create an account or log in to access your rooms.</p><div class="tabs"><button class="btn" id="loginTab" onclick="showAuth('login')">LOG IN</button><button class="secondary" id="registerTab" onclick="showAuth('register')">REGISTER</button></div><div id="authForm"><div class="label">CALLSIGN</div><input id="authCallsign" maxlength="10" placeholder="3–10 letters or numbers" autocomplete="username"><div class="label">PASSWORD</div><input id="authPassword" type="password" placeholder="At least 8 characters" autocomplete="current-password"><label class="check"><input id="remember" type="checkbox" checked> Remember me on this device</label><button class="btn full" id="authSubmit" onclick="submitAuth()">LOG IN</button><div id="authError" class="error"></div></div></section>
<section id="chatPanel" class="panel"><aside class="sidebar"><div class="tiny">CURRENT ROOM</div><div id="currentRoom" class="roomname">---</div><div class="tiny" style="margin-top:12px">CONNECTED USERS</div><div id="members" class="memberlist"></div><button class="secondary" onclick="openRoomTools()">ROOM TOOLS</button><button class="secondary" onclick="leaveRoom()">LEAVE ROOM</button><button class="secondary" style="margin-top:auto" onclick="logout()">LOG OUT</button></aside><div class="chatmain"><div class="topbar"><strong>MORVEX CHAT</strong><span id="unread"></span><button class="secondary" onclick="clearDraft()">CLEAR MORSE</button></div><div id="chat" class="messages"></div><div class="composer"><input id="messageInput" placeholder="Write a message..." autocomplete="off"><button class="btn" onclick="sendText()">SEND</button></div><div class="morsebox"><div class="morsehead"><span>MORSE KEY</span><span id="keyboardStatus">Keyboard mode OFF</span></div><div id="morsePreview" class="preview">Waiting for Morse input...</div><div class="controls"><button id="keyButton" class="key">HOLD TO SEND</button><button id="keyboardToggle" class="secondary" onclick="toggleKeyboardMode()">KEYBOARD OFF</button><button class="btn" onclick="sendMorseMessage()">SEND MORSE</button></div><div class="smallnote">Short press = dot. Long press = dash. Spacebar works when keyboard mode is enabled.</div></div></div></section>
</main></div>
<div id="modal" class="modal hidden"><div class="modalbox"><div style="display:flex;justify-content:space-between;align-items:center"><h2 id="modalTitle">Settings</h2><button class="secondary" onclick="closeModal()">CLOSE</button></div><div id="modalBody"></div></div></div>
<script>
const socket=io({autoConnect:false});let me=null,room=null,owner=false,keyboardMode=false,spaceDown=false,keyStart=0,currentLetter='',morseBuffer='',letterTimer=null,wordTimer=null,settings={sound:true,speed:1,dot:120,dash:360,soundType:'beep',autoSpace:true,practice:false};let unread=0,tab='login';
const $=id=>document.getElementById(id);const api=async(url,data)=>{const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data||{})});const j=await r.json();if(!r.ok||!j.ok)throw Error(j.error||'Request failed');return j};
function showAuth(which){tab=which;$('loginTab').className=which==='login'?'btn':'secondary';$('registerTab').className=which==='register'?'btn':'secondary';$('authSubmit').textContent=which==='login'?'LOG IN':'CREATE ACCOUNT';$('authPassword').autocomplete=which==='login'?'current-password':'new-password';$('authError').textContent=''}
async function submitAuth(){
    const button = $('authSubmit');
    button.disabled = true;
    button.textContent = 'PLEASE WAIT...';

    try {
        const callsign = $('authCallsign').value.trim().toUpperCase();
        const password = $('authPassword').value;

        const j = await api('/api/' + tab, {
            callsign,
            password,
            remember: $('remember').checked
        });

        me = j.user;
        startApp();
    } catch (e) {
        $('authError').textContent = e.message;
    } finally {
        button.disabled = false;
        button.textContent = tab === 'login' ? 'LOG IN' : 'CREATE ACCOUNT';
    }
}
async function startApp(){ $('auth').classList.add('hidden');$('chatPanel').style.display='grid';$('settingsTop').classList.remove('hidden');$('accountTop').classList.remove('hidden');loadSettings();socket.connect();$('currentRoom').textContent='No room yet';showRoomChooser();}
async function boot(){try{const r=await fetch('/api/me');const j=await r.json();if(j.ok){me=j.user;startApp()}}catch(e){}}
function showRoomChooser(){openModal('ROOMS',`<p class="sub">Create a new room or join an existing one.</p><div class="label">CREATE ROOM</div><input id="newRoom" placeholder="Room name (3–24 characters)"><input id="newCode" type="password" placeholder="Room access code (4–64 characters)"><label class="check"><input id="newInvite" type="checkbox"> Invite-only room</label><button class="btn full" onclick="createRoom()">CREATE ROOM</button><div class="label">JOIN ROOM</div><input id="joinName" placeholder="Room name"><input id="joinCode" type="password" placeholder="Access code (if required)"><input id="joinInvite" placeholder="Invite token (if required)"><button class="btn full" onclick="joinRoom()">JOIN ROOM</button><div id="roomError" class="error"></div>`)}
async function createRoom(){try{const name=$('newRoom').value.trim().toUpperCase(),code=$('newCode').value,invite_only=$('newInvite').checked;socket.emit('create_room',{name,code,invite_only});}catch(e){$('roomError').textContent=e.message}}
async function joinRoom(){socket.emit('join_room',{name:$('joinName').value.trim().toUpperCase(),code:$('joinCode').value,invite_token:$('joinInvite').value.trim()})}
socket.on('connect',()=>{});socket.on('connect_error',()=>{});socket.on('error_message',d=>{const e=$('roomError');if(e)e.textContent=d.message||'Something went wrong.';else alert(d.message||'Something went wrong.')});
socket.on('joined_room',d=>{room=d.room;owner=!!d.owner;closeModal();$('currentRoom').textContent=room;$('chat').innerHTML='';(d.history||[]).forEach(addMessage);updateMembers(d.members||[]);$('unread').textContent='';unread=0;});socket.on('new_message',m=>{const atBottom=$('chat').scrollHeight-$('chat').scrollTop-$('chat').clientHeight<30;addMessage(m);if(!atBottom&&m.callsign!==me.callsign){unread++;$('unread').textContent=unread+' unread message'+(unread===1?'':'s');document.title='('+unread+') MORVEX';playTone(130)}else{unread=0;$('unread').textContent='';}});socket.on('system_message',d=>{const el=document.createElement('div');el.className='system';el.textContent=(d.text||'')+' • '+(d.time||'');$('chat').appendChild(el);$('chat').scrollTop=$('chat').scrollHeight});socket.on('members_update',updateMembers);socket.on('room_deleted',()=>{room=null;$('chatPanel').style.display='none';$('currentRoom').textContent='No room';showRoomChooser()});
function addMessage(m){const w=document.createElement('div');w.className='message';const h=document.createElement('div');h.className='mhead';const n=document.createElement('span');n.className='mname';n.textContent=m.callsign||'SYSTEM';const t=document.createElement('span');t.className='mtime';t.textContent=m.time||'';h.append(n,t);const tx=document.createElement('div');tx.className='mtext';tx.textContent=m.text||'';w.append(h,tx);if(m.morse){const mc=document.createElement('div');mc.className='mmorse';mc.textContent='MORSE: '+m.morse;w.append(mc)}const tools=document.createElement('div');tools.className='msgtools';const cp=document.createElement('button');cp.className='secondary';cp.textContent='COPY';cp.onclick=()=>navigator.clipboard.writeText(m.text||m.morse||'').then(()=>cp.textContent='COPIED').catch(()=>cp.textContent='FAILED');tools.append(cp);w.append(tools);$('chat').append(w);$('chat').scrollTop=$('chat').scrollHeight}
function updateMembers(list){$('members').innerHTML='';list.forEach(m=>{const d=document.createElement('div');d.className='member';if(m.profile_url){const img=document.createElement('img');img.className='avatar';img.src=m.profile_url;img.alt='';img.referrerPolicy='no-referrer';d.append(img)}const label=document.createElement('span');label.textContent=' '+m.callsign+(m.status?' · '+m.status:'');d.append(label);$('members').append(d)})}
function sendText(){const input=$('messageInput'),text=input.value.trim();if(!text||!room)return;socket.emit('send_message',{type:'text',text});input.value=''}$('messageInput').addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();sendText()}});
function leaveRoom(){socket.emit('leave_room');room=null;$('currentRoom').textContent='No room';$('chat').innerHTML='';showRoomChooser()}
function updatePreview(){const p=[];if(morseBuffer.trim())p.push(morseBuffer.trim());if(currentLetter)p.push(currentLetter);$('morsePreview').textContent=p.length?p.join(' '):'Waiting for Morse input...'}
function playTone(duration){if(!settings.sound)return;try{const ctx=new(window.AudioContext||window.webkitAudioContext)(),osc=ctx.createOscillator(),gain=ctx.createGain();osc.type=settings.soundType==='sine'?'sine':settings.soundType==='triangle'?'triangle':'square';osc.frequency.value=650;gain.gain.value=.045;osc.connect(gain);gain.connect(ctx.destination);osc.start();osc.stop(ctx.currentTime+duration/1000);osc.onended=()=>ctx.close()}catch(e){}}
function startKey(){if(!room||spaceDown)return;spaceDown=true;keyStart=Date.now();clearTimeout(letterTimer);clearTimeout(wordTimer);$('keyButton').classList.add('active')}
function stopKey(){if(!spaceDown)return;spaceDown=false;const duration=Date.now()-keyStart;const isDot=duration<settings.dot*settings.speed;const symbol=isDot?'.':'-';currentLetter+=symbol;playTone(isDot?settings.dot:settings.dash);$('keyButton').classList.remove('active');updatePreview();clearTimeout(letterTimer);clearTimeout(wordTimer);letterTimer=setTimeout(finishLetter,Math.max(350,850/settings.speed));wordTimer=setTimeout(addWordGap,settings.autoSpace?5000:0)}
function finishLetter(){if(!currentLetter)return;morseBuffer+=currentLetter+' ';currentLetter='';updatePreview()}function addWordGap(){if(currentLetter)finishLetter();morseBuffer=morseBuffer.trimEnd();if(morseBuffer&&!morseBuffer.endsWith('/'))morseBuffer+=' / ';updatePreview()}function clearDraft(){clearTimeout(letterTimer);clearTimeout(wordTimer);currentLetter='';morseBuffer='';spaceDown=false;$('keyButton').classList.remove('active');updatePreview()}
function sendMorseMessage(){if(!room)return;clearTimeout(letterTimer);clearTimeout(wordTimer);if(currentLetter)finishLetter();const code=morseBuffer.trim();if(!code)return;socket.emit('send_message',{type:'morse',morse:code});clearDraft()}
$('keyButton').addEventListener('pointerdown',e=>{e.preventDefault();$('keyButton').setPointerCapture(e.pointerId);startKey()});$('keyButton').addEventListener('pointerup',e=>{e.preventDefault();stopKey()});$('keyButton').addEventListener('pointercancel',stopKey);$('keyButton').addEventListener('lostpointercapture',stopKey);
function toggleKeyboardMode(){keyboardMode=!keyboardMode;$('keyboardStatus').textContent='Keyboard mode '+(keyboardMode?'ON':'OFF');$('keyboardToggle').textContent='KEYBOARD '+(keyboardMode?'ON':'OFF')}
window.addEventListener('keydown',e=>{if(e.code!=='Space'||!keyboardMode||!room)return;const t=e.target;if(t.tagName==='INPUT'||t.tagName==='TEXTAREA')return;e.preventDefault();if(!e.repeat)startKey()},true);window.addEventListener('keyup',e=>{if(e.code==='Space'&&spaceDown){e.preventDefault();stopKey()}},true);window.addEventListener('blur',()=>{if(spaceDown)stopKey()});
function openModal(title,html){$('modalTitle').textContent=title;$('modalBody').innerHTML=html;$('modal').classList.remove('hidden')}function closeModal(){$('modal').classList.add('hidden')}
function loadSettings(){try{settings={...settings,...JSON.parse(localStorage.getItem('morvex_settings')||'{}')}}catch(e){}}
function saveSettings(){localStorage.setItem('morvex_settings',JSON.stringify(settings));closeModal()}
function openSettings(){openModal('MORSE & CHAT SETTINGS',`<div class="grid2"><label class="check"><input id="sSound" type="checkbox" ${settings.sound?'checked':''}> Sound effects</label><label class="check"><input id="sAuto" type="checkbox" ${settings.autoSpace?'checked':''}> Automatic word spacing</label></div><div class="label">MORSE SPEED</div><input id="sSpeed" type="range" min="0.5" max="2" step="0.1" value="${settings.speed}"><div class="label">DOT LENGTH (MS)</div><input id="sDot" type="number" min="50" max="1000" value="${settings.dot}"><div class="label">DASH LENGTH (MS)</div><input id="sDash" type="number" min="100" max="2000" value="${settings.dash}"><div class="label">SOUND TYPE</div><select id="sType"><option value="beep">Classic</option><option value="sine">Soft sine</option><option value="triangle">Triangle</option></select><button class="btn full" onclick="previewTone()">TEST SOUND</button><label class="check"><input id="sPractice" type="checkbox" ${settings.practice?'checked':''}> Enable practice mode</label><button class="secondary" onclick="openPractice()">OPEN MORSE PRACTICE</button><button class="btn full" onclick="saveSettingsUI()">SAVE SETTINGS</button>`);$('sType').value=settings.soundType}
function saveSettingsUI(){settings={sound:$('sSound').checked,autoSpace:$('sAuto').checked,speed:Math.max(.5,Math.min(2,Number($('sSpeed').value)||1)),dot:Math.max(50,Math.min(1000,Number($('sDot').value)||120)),dash:Math.max(100,Math.min(2000,Number($('sDash').value)||360)),soundType:$('sType').value,practice:$('sPractice').checked};saveSettings()}
function previewTone(){playTone(250)}function openPractice(){openModal('MORSE PRACTICE',`<p class="sub">Translate a short message into International Morse code, then check your answer.</p><input id="practiceText" placeholder="Type a word or short sentence"><button class="btn full" onclick="practiceConvert()">CONVERT TO MORSE</button><div class="label">MORSE RESULT</div><div id="practiceResult" class="preview"></div><button class="secondary" onclick="practicePlay()">PLAY MORSE</button><div id="practiceError" class="error"></div>`)}function practiceConvert(){const value=$('practiceText').value.trim().toUpperCase();if(!value){$('practiceError').textContent='Enter some text first.';return}$('practiceResult').textContent=toMorse(value);$('practiceError').textContent=''}function toMorse(v){return v.split(/\s+/).map(w=>[...w].map(c=>({'.':'.'}[c]||morseMap[c]||'')).filter(Boolean).join(' ')).join(' / ')}const morseMap={};
// Fill browser-side international Morse table for practice.
Object.assign(morseMap,{'A':'.-','B':'-...','C':'-.-.','D':'-..','E':'.','F':'..-.','G':'--.','H':'....','I':'..','J':'.---','K':'-.-','L':'.-..','M':'--','N':'-.','O':'---','P':'.--.','Q':'--.-','R':'.-.','S':'...','T':'-','U':'..-','V':'...-','W':'.--','X':'-..-','Y':'-.--','Z':'--..','0':'-----','1':'.----','2':'..---','3':'...--','4':'....-','5':'.....','6':'-....','7':'--...','8':'---..','9':'----.','?':'..--..','.':'.-.-.-',',':'--..--'});function practicePlay(){const s=$('practiceResult').textContent;if(!s)return;let delay=0;for(const ch of s){if(ch==='.'||ch==='-'){setTimeout(()=>playTone(ch==='.'?settings.dot:settings.dash),delay);delay+=(ch==='.'?settings.dot:settings.dash)+180}else delay+=300}}
function openAccount(){openModal('ACCOUNT',`<div class="label">CALLSIGN</div><input id="newCallsign" value="${escapeHtml(me.callsign)}" maxlength="10"><div class="label">PROFILE IMAGE URL</div><input id="profileUrl" value="${escapeHtml(me.profile_url||'')}" placeholder="https://...image.jpg"><div class="label">STATUS</div><input id="profileStatus" value="${escapeHtml(me.status||'Online')}" maxlength="40"><button class="btn full" onclick="saveProfile()">SAVE PROFILE</button><div class="label">CHANGE PASSWORD</div><input id="oldPassword" type="password" placeholder="Current password"><input id="newPassword" type="password" placeholder="New password (8+ characters)"><button class="secondary" onclick="changePassword()">CHANGE PASSWORD</button><div id="accountError" class="error"></div>`)}function escapeHtml(v){return String(v||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
async function saveProfile(){try{const j=await api('/api/profile',{callsign:$('newCallsign').value.trim().toUpperCase(),profile_url:$('profileUrl').value.trim(),status:$('profileStatus').value.trim()});me=j.user;closeModal();}catch(e){$('accountError').textContent=e.message}}
async function changePassword(){try{await api('/api/password',{old_password:$('oldPassword').value,new_password:$('newPassword').value});$('accountError').textContent='Password updated.';$('oldPassword').value='';$('newPassword').value=''}catch(e){$('accountError').textContent=e.message}}
function openRoomTools(){if(!room){showRoomChooser();return}openModal('ROOM TOOLS',`<p class="sub">Room: ${escapeHtml(room)} ${owner?'(owner)':''}</p><button class="secondary" onclick="copyRoomName()">COPY ROOM NAME</button><button class="secondary" onclick="getInvite()">GENERATE / VIEW INVITE TOKEN</button><div id="inviteResult" class="error"></div>${owner?'<button class="btn danger full" onclick="deleteRoom()">DELETE ROOM</button>':''}`)}function copyRoomName(){navigator.clipboard.writeText(room)}async function getInvite(){try{const j=await api('/api/invite',{room});$('inviteResult').textContent='Invite token: '+j.invite_token+' (share only with people you trust).'}catch(e){$('inviteResult').textContent=e.message}}async function deleteRoom(){if(!confirm('Delete this room and its stored message history?'))return;try{await api('/api/delete-room',{room});closeModal();leaveRoom()}catch(e){$('inviteResult').textContent=e.message}}
async function logout(){try{await api('/api/logout',{})}catch(e){}socket.disconnect();location.reload()}
boot();
</script></body></html>'''

@app.route('/')
def index(): return render_template_string(HTML)

@app.post('/api/register')
def register():
    data=request.get_json(silent=True) or {}; callsign=str(data.get('callsign','')).strip().upper(); password=str(data.get('password',''))
    if not valid_callsign(callsign): return jsonify(ok=False,error='Callsign must be 3–10 letters or numbers.'),400
    if len(password)<8: return jsonify(ok=False,error='Password must contain at least 8 characters.'),400
    try:
        with db() as con:
            cur=con.execute('INSERT INTO users(callsign,password_hash,created_at) VALUES(?,?,?)',(callsign,hash_password(password),now())); uid=cur.lastrowid
    except sqlite3.IntegrityError: return jsonify(ok=False,error='That callsign is already registered.'),409
    session['user_id']=uid; session.permanent=bool(data.get('remember'))
    return jsonify(ok=True,user=current_user())
@app.get('/api/debug')
def debug():
    with db() as con:
        users = con.execute(
            'SELECT id, callsign FROM users'
        ).fetchall()

    return jsonify(
        database=os.path.abspath(DB_PATH),
        accounts=[u['callsign'] for u in users]
    )

@app.post('/api/login')
def login():
    data = request.get_json(silent=True) or {}

    callsign = str(data.get('callsign', '')).strip().upper()
    password = str(data.get('password', ''))

    with db() as con:
        user = con.execute(
            'SELECT * FROM users WHERE callsign=?',
            (callsign,)
        ).fetchone()

        if not user:
            print("MORVEX LOGIN DEBUG: account not found:", callsign)
        else:
            print("MORVEX LOGIN DEBUG: account found:", callsign)
            print("MORVEX LOGIN DEBUG: password hash valid:",
                  verify_password(password, user['password_hash']))

    if not user or not verify_password(password, user['password_hash']):
        return jsonify(ok=False, error='Incorrect callsign or password.'), 401

    session.clear()
    session['user_id'] = user['id']
    session.permanent = bool(data.get('remember'))

    return jsonify(ok=True, user=current_user())
@app.get('/api/me')
def me():
    user=current_user()
    return jsonify(ok=bool(user),user=user)

@app.post('/api/logout')
def logout_api(): session.clear(); return jsonify(ok=True)

@app.post('/api/profile')
@login_required
def profile():
    data=request.get_json(silent=True) or {}; callsign=str(data.get('callsign','')).strip().upper(); url=str(data.get('profile_url','')).strip(); status=str(data.get('status','Online')).strip()[:40]
    if not valid_callsign(callsign): return jsonify(ok=False,error='Callsign must be 3–10 letters or numbers.'),400
    if url and (not url.startswith('https://') or len(url)>500): return jsonify(ok=False,error='Profile image must be an HTTPS image URL.'),400
    try:
        with db() as con: con.execute('UPDATE users SET callsign=?,profile_url=?,status=? WHERE id=?',(callsign,url,status or 'Online',session['user_id']))
    except sqlite3.IntegrityError: return jsonify(ok=False,error='That callsign is already in use.'),409
    return jsonify(ok=True,user=current_user())

@app.post('/api/password')
@login_required
def password_api():
    data=request.get_json(silent=True) or {}; old=str(data.get('old_password','')); new=str(data.get('new_password',''))
    with db() as con: user=con.execute('SELECT password_hash FROM users WHERE id=?',(session['user_id'],)).fetchone()
    if not user or not verify_password(old,user['password_hash']): return jsonify(ok=False,error='Current password is incorrect.'),400
    if len(new)<8: return jsonify(ok=False,error='New password must contain at least 8 characters.'),400
    with db() as con: con.execute('UPDATE users SET password_hash=? WHERE id=?',(hash_password(new),session['user_id']))
    return jsonify(ok=True)

@app.post('/api/invite')
@login_required
def invite_api():
    data=request.get_json(silent=True) or {}; room=room_by_name(str(data.get('room','')).upper())
    if not room: return jsonify(ok=False,error='Room not found.'),404
    if room['owner_id']!=session['user_id']: return jsonify(ok=False,error='Only the room owner can view the invite token.'),403
    return jsonify(ok=True,invite_token=room['invite_token'])

@app.post('/api/delete-room')
@login_required
def delete_room_api():
    data=request.get_json(silent=True) or {}; name=str(data.get('room','')).upper()
    with db() as con:
        row=con.execute('SELECT id,owner_id FROM rooms WHERE name=?',(name,)).fetchone()
        if not row: return jsonify(ok=False,error='Room not found.'),404
        if row['owner_id']!=session['user_id']: return jsonify(ok=False,error='Only the owner can delete this room.'),403
        con.execute('DELETE FROM rooms WHERE id=?',(row['id'],))
    socketio.emit('room_deleted',{'room':name},to=name)
    return jsonify(ok=True)

@socketio.on('connect')
def on_connect():
    if not current_user(): return False

@socketio.on('disconnect')
def on_disconnect():
    with lock: leave_current(request.sid)

@socketio.on('create_room')
def create_room(data):
    emit('error_message', {
        'message': 'Creating rooms is disabled in MORVEX.'
    })

@socketio.on('join_room')
def join_room_event(data):
    user=current_user()
    if not user: emit('error_message',{'message':'Please log in again.'}); return
    data=data or {}; name=str(data.get('name','')).strip().upper(); code=str(data.get('code','')); invite=str(data.get('invite_token',''))
    with db() as con: row=con.execute('SELECT * FROM rooms WHERE name=?',(name,)).fetchone()
    if not row: emit('error_message',{'message':'Room not found.'}); return
    if row['invite_only']:
        if not invite or not hmac.compare_digest(row['invite_token'],invite): emit('error_message',{'message':'This is an invite-only room. Ask the owner for an invite token.'}); return
    elif not hmac.compare_digest(row['code_hash'],hash_code(code)):
        emit('error_message',{'message':'Incorrect access code.'}); return
    join_existing_room(name,user)

def join_existing_room(name,user):
    with lock:
        leave_current(request.sid)
        join_room(name); connected[request.sid]={'user_id':user['id'],'room':name}
    r=room_by_name(name)
    with db() as con:
        history=con.execute('SELECT callsign,text,morse,created_at FROM messages WHERE room_id=? ORDER BY id DESC LIMIT ?',(r['id'],MAX_HISTORY)).fetchall()
    history=[{'callsign':x['callsign'],'text':x['text'],'morse':x['morse'],'time':x['created_at'][11:16]} for x in reversed(history)]
    emit('joined_room',{'room':name,'owner':r['owner_id']==user['id'],'history':history,'members':members_for(name)})
    socketio.emit('system_message',{'text':user['callsign']+' joined the room.','time':datetime.utcnow().strftime('%H:%M')},to=name)
    broadcast_members(name)

@socketio.on('leave_room')
def leave_room_event():
    with lock: leave_current(request.sid)

@socketio.on('send_message')
def send_message(data):
    info=connected.get(request.sid); user=current_user()
    if not info or not user: emit('error_message',{'message':'Join a room before sending messages.'}); return
    data=data or {}; kind=data.get('type','text')
    if kind=='morse':
        morse=str(data.get('morse','')).strip()
        if not morse or len(morse)>2000 or not re.fullmatch(r'[.\-/ ]+',morse): emit('error_message',{'message':'Invalid Morse code.'}); return
        text=morse_to_text(morse)
        if not text: emit('error_message',{'message':'No valid Morse characters found.'}); return
    else:
        text=str(data.get('text','')).strip()
        if not text or len(text)>2000: return
        morse=text_to_morse(text)
    room_name=info['room']; r=room_by_name(room_name)
    if not r: emit('error_message',{'message':'Room no longer exists.'}); return
    timestamp=now()
    with db() as con:
        con.execute('INSERT INTO messages(room_id,user_id,callsign,text,morse,created_at) VALUES(?,?,?,?,?,?)',(r['id'],user['id'],user['callsign'],text,morse,timestamp))
        con.execute('DELETE FROM messages WHERE room_id=? AND id NOT IN (SELECT id FROM messages WHERE room_id=? ORDER BY id DESC LIMIT ?)',(r['id'],r['id'],MAX_HISTORY))
    socketio.emit('new_message',{'callsign':user['callsign'],'text':text,'morse':morse,'time':timestamp[11:16]},to=room_name)

@socketio.on('room_deleted')
def noop(): pass

if __name__=='__main__':
    print(f'{APP_NAME} running at http://127.0.0.1:{PORT}')
    socketio.run(app,host='0.0.0.0',port=PORT,debug=False,allow_unsafe_werkzeug=True)
