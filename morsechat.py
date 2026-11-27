
import os
import re
import sqlite3
import secrets
import hashlib
import hmac
from datetime import datetime, timedelta
from functools import wraps
from threading import RLock

from flask import Flask, render_template_string, request, jsonify, session
from flask_socketio import SocketIO, emit, join_room, leave_room

APP_NAME = "MORVEX"
PORT = int(os.environ.get("PORT", "5000"))
DB_PATH = os.environ.get(
    "MORVEX_DB_PATH",
    os.path.join("instance", "morvex.sqlite3")
)
MAX_HISTORY = 200

OWNER_CALLSIGN = "OW12NER"
FIXED_CHANNELS = ["CH1", "CH2", "CH3", "CH4", "CH5"]

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ.get("MORVEX_SECRET_KEY") or secrets.token_hex(32),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("RENDER") is not None,
    PERMANENT_SESSION_LIFETIME=timedelta(days=30)
)

socketio = SocketIO(app, async_mode="threading", cors_allowed_origins=None)
lock = RLock()
connected = {}

MORSE = {
    "A": ".-", "B": "-...", "C": "-.-.", "D": "-..",
    "E": ".", "F": "..-.", "G": "--.", "H": "....",
    "I": "..", "J": ".---", "K": "-.-", "L": ".-..",
    "M": "--", "N": "-.", "O": "---", "P": ".--.",
    "Q": "--.-", "R": ".-.", "S": "...", "T": "-",
    "U": "..-", "V": "...-", "W": ".--", "X": "-..-",
    "Y": "-.--", "Z": "--..",
    "0": "-----", "1": ".----", "2": "..---",
    "3": "...--", "4": "....-", "5": ".....",
    "6": "-....", "7": "--...", "8": "---..",
    "9": "----.",
    ".": ".-.-.-", ",": "--..--", "?": "..--..",
    "'": ".----.", "!": "-.-.--", "/": "-..-.",
    "(": "-.--.", ")": "-.--.-", "&": ".-...",
    ":": "---...", ";": "-.-.-.", "=": "-...-",
    "+": ".-.-.", "-": "-....-", "_": "..--.-",
    '"': ".-..-.", "$": "...-..-", "@": ".--.-."
}
REVERSE_MORSE = {v: k for k, v in MORSE.items()}


def now():
    return datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


def db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=20000")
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
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), salt, 310000
    )
    return salt.hex() + "$" + digest.hex()


def verify_password(password, stored):
    try:
        salt_hex, digest_hex = stored.split("$", 1)
        test = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode(),
            bytes.fromhex(salt_hex),
            310000
        ).hex()
        return hmac.compare_digest(test, digest_hex)
    except Exception:
        return False


def hash_code(code):
    return hashlib.sha256(code.encode()).hexdigest()


def valid_callsign(value):
    return bool(re.fullmatch(r"[A-Z0-9]{3,10}", value))


def is_owner(user):
    return bool(user and user["callsign"] == OWNER_CALLSIGN)


def current_user():
    uid = session.get("user_id")
    if not uid:
        return None

    with db() as con:
        row = con.execute(
            "SELECT id,callsign,profile_url,status FROM users WHERE id=?",
            (uid,)
        ).fetchone()

    return dict(row) if row else None


def login_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not current_user():
            return jsonify(ok=False, error="Please log in first."), 401
        return fn(*args, **kwargs)
    return wrapped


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
    """
    Creates the system channels after the OW12NER account exists.
    Existing rooms and messages are never deleted.
    """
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

        custom = row["value"] if row else "CUSTOM"

        if not row:
            con.execute(
                "INSERT INTO app_settings(key,value) VALUES('custom_channel',?)",
                (custom,)
            )

        for name in FIXED_CHANNELS + [custom]:
            con.execute(
                """
                INSERT OR IGNORE INTO rooms
                (name,owner_id,code_hash,invite_only,invite_token,created_at)
                VALUES(?,?,?,?,?,?)
                """,
                (
                    name,
                    owner["id"],
                    hash_code("MORVEX_PUBLIC_CHANNEL"),
                    0,
                    secrets.token_urlsafe(16),
                    now()
                )
            )


ensure_channels()


def text_to_morse(value):
    return " / ".join(
        " ".join(MORSE[c] for c in word if c in MORSE)
        for word in value.upper().split()
    )


def morse_to_text(code):
    words = []
    for word in code.strip().split("/"):
        decoded = "".join(
            REVERSE_MORSE.get(x, "")
            for x in word.strip().split()
        )
        if decoded:
            words.append(decoded)
    return " ".join(words)


def room_by_name(name):
    with db() as con:
        row = con.execute(
            "SELECT * FROM rooms WHERE name=?",
            (name,)
        ).fetchone()
    return dict(row) if row else None


def get_room_members(room_name):
    result = []

    with lock:
        items = list(connected.values())

    for item in items:
        if item.get("room") != room_name:
            continue

        with db() as con:
            user = con.execute(
                "SELECT callsign,profile_url,status FROM users WHERE id=?",
                (item["user_id"],)
            ).fetchone()

        if user:
            result.append(dict(user))

    return sorted(result, key=lambda x: x["callsign"])


def broadcast_members(room_name):
    socketio.emit(
        "members_update",
        get_room_members(room_name),
        to=room_name
    )


def leave_current(sid):
    with lock:
        info = connected.pop(sid, None)

    if not info:
        return

    old_room = info.get("room")

    if old_room:
        leave_room(old_room)
        socketio.emit(
            "system_message",
            {
                "text": "A user left the room.",
                "time": datetime.utcnow().strftime("%H:%M")
            },
            to=old_room
        )
        broadcast_members(old_room)


HTML = r"""
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>MORVEX</title>
<script src="https://cdn.socket.io/4.8.1/socket.io.min.js"></script>
<style>
:root{
 --bg:#080d16;--panel:#101827;--panel2:#0c1421;
 --line:#253248;--text:#e8edf5;--muted:#8da0b8;
 --blue:#67b7ff;--accent:#2389e5;--bubble:#142238
}
*{box-sizing:border-box}
html,body{margin:0;width:100%;height:100%;overflow:hidden;
 background:var(--bg);color:var(--text);font-family:Arial,sans-serif}
button,input{font:inherit}
button{cursor:pointer}
#app{height:100%;display:flex;flex-direction:column}
header{height:62px;flex-shrink:0;background:var(--panel);
 border-bottom:1px solid var(--line);display:flex;align-items:center;
 justify-content:space-between;padding:0 22px}
.logo{font-size:23px;font-weight:800;letter-spacing:4px;color:var(--blue)}
.header-right{display:flex;gap:10px;align-items:center;color:var(--muted);font-size:11px}
main{flex:1;min-height:0;display:flex;justify-content:center;padding:14px}
.panel{width:100%;max-width:1150px;min-height:0;background:var(--panel);
 border:1px solid var(--line);border-radius:14px;overflow:hidden}
#auth{max-width:460px;align-self:center;height:auto;max-height:100%;padding:24px;overflow:auto}
h1{font-size:24px;margin:0 0 8px}
.sub{color:var(--muted);font-size:13px;line-height:1.5;margin-bottom:20px}
.label{color:var(--blue);font-size:11px;font-weight:bold;letter-spacing:1.3px;margin:15px 0 7px}
input{width:100%;height:41px;background:var(--bg);border:1px solid #2b3a50;
 border-radius:8px;padding:0 11px;color:white;outline:none;margin-bottom:8px}
input:focus{border-color:var(--accent)}
input::placeholder{color:#66768c}
.btn{border:0;border-radius:8px;background:var(--accent);color:white;
 font-weight:bold;padding:11px 14px}
.btn:hover{filter:brightness(1.1)}
.btn.full{width:100%;margin-top:5px}
.secondary{background:#1b293d;border:1px solid #344861;color:#dce9f7;
 border-radius:8px;padding:9px 11px}
.danger{background:#51272d;border:1px solid #85424a;color:#ffe0e0}
.error{color:#ff8585;font-size:12px;min-height:18px;margin-top:8px}
.tabs{display:flex;gap:7px;margin:12px 0}
.tabs button{flex:1}
.hidden{display:none!important}
#chatPanel{display:none;height:100%;grid-template-columns:220px minmax(0,1fr)}
.sidebar{background:var(--panel2);border-right:1px solid var(--line);
 padding:15px;display:flex;flex-direction:column;gap:10px;
 min-height:0;overflow:auto}
.tiny{font-size:10px;color:var(--muted);letter-spacing:1px}
.roomname{font-size:18px;font-weight:bold;overflow-wrap:anywhere}
.memberlist{display:flex;flex-direction:column;gap:9px;overflow:auto}
.member{font-size:12px;overflow-wrap:anywhere}
.member:before{content:'●';color:#4bd49a;margin-right:7px}
.chatmain{min-width:0;min-height:0;padding:14px;display:flex;flex-direction:column;gap:10px}
.topbar{display:flex;justify-content:space-between;align-items:center;gap:8px}
.topbar strong{font-size:17px}
#unread{color:#f0bd63;font-size:11px}
.messages{flex:1;min-height:0;overflow:auto;background:var(--bg);
 border:1px solid var(--line);border-radius:9px;padding:11px;
 display:flex;flex-direction:column;gap:9px}
.message{background:var(--bubble);padding:9px 10px;border-radius:8px;overflow-wrap:anywhere}
.mhead{display:flex;justify-content:space-between;gap:10px;margin-bottom:5px}
.mname{color:var(--blue);font-size:12px;font-weight:bold}
.mtime{color:#72839a;font-size:10px}
.mtext{font-size:14px;white-space:pre-wrap;line-height:1.4}
.mmorse{font:12px monospace;color:#91b8dc;margin-top:5px}
.msgtools{display:flex;justify-content:flex-end;margin-top:6px}
.msgtools button{font-size:10px;padding:4px 7px}
.system{text-align:center;color:var(--muted);font-size:11px}
.composer{display:flex;gap:7px}
.composer input{margin:0;flex:1;min-width:0}
.morsebox{background:var(--panel2);border:1px solid var(--line);
 border-radius:9px;padding:10px;flex-shrink:0}
.morsehead{display:flex;justify-content:space-between;gap:8px;
 color:var(--muted);font-size:11px;margin-bottom:7px}
.preview{min-height:23px;color:var(--blue);font:14px monospace;
 overflow-wrap:anywhere;margin-bottom:8px}
.controls{display:flex;gap:7px}
.controls button{min-height:40px}
.key{flex:1;background:#183b5b;border:1px solid #327bb5;color:white;
 border-radius:8px;font-weight:bold;touch-action:none;user-select:none}
.key.active{background:var(--accent)}
.smallnote{color:#71849d;font-size:10px;margin-top:7px}
.modal{position:fixed;inset:0;background:#000a;display:flex;
 align-items:center;justify-content:center;padding:15px;z-index:5}
.modalbox{width:min(560px,100%);max-height:90vh;overflow:auto;
 background:var(--panel);border:1px solid var(--line);border-radius:13px;padding:20px}
.modalbox h2{margin:0 0 12px}
.channel-list{display:grid;grid-template-columns:1fr 1fr;gap:9px}
.channel-button{min-height:54px;font-weight:bold;letter-spacing:1px}
@media(max-width:700px){
 header{height:52px;padding:0 12px}
 .logo{font-size:19px}
 main{padding:6px}
 #chatPanel{grid-template-columns:108px minmax(0,1fr)}
 .sidebar{padding:8px;gap:8px}
 .roomname{font-size:13px}
 .chatmain{padding:7px;gap:7px}
 .topbar strong{font-size:14px}
 .secondary{font-size:10px;padding:7px}
 .controls{flex-wrap:wrap}
 .key{min-width:100%}
 .composer button{padding:8px}
}
</style>
</head>
<body>
<div id="app">
<header>
 <div class="logo">MORVEX</div>
 <div class="header-right">
  <span>MORSE COMMUNICATION NETWORK</span>
  <button id="accountTop" class="secondary hidden" onclick="openAccount()">ACCOUNT</button>
 </div>
</header>
<main>
<section id="auth" class="panel">
 <h1>Welcome to MORVEX</h1>
 <p class="sub">Create an account or log in to access your channels.</p>
 <div class="tabs">
  <button class="btn" id="loginTab" onclick="showAuth('login')">LOG IN</button>
  <button class="secondary" id="registerTab" onclick="showAuth('register')">REGISTER</button>
 </div>
 <div class="label">CALLSIGN</div>
 <input id="authCallsign" maxlength="10" placeholder="3–10 letters or numbers">
 <div class="label">PASSWORD</div>
 <input id="authPassword" type="password" placeholder="At least 8 characters">
 <label style="font-size:12px;color:#cbd7e5">
  <input id="remember" type="checkbox" checked style="width:auto;height:auto"> Remember me
 </label>
 <button class="btn full" id="authSubmit" onclick="submitAuth()">LOG IN</button>
 <div id="authError" class="error"></div>
</section>

<section id="chatPanel" class="panel">
 <aside class="sidebar">
  <div class="tiny">CURRENT CHANNEL</div>
  <div id="currentRoom" class="roomname">---</div>
  <div class="tiny" style="margin-top:12px">CONNECTED USERS</div>
  <div id="members" class="memberlist"></div>
  <button class="secondary" onclick="showRoomChooser()">CHANNELS</button>
  <button class="secondary" onclick="leaveRoom()">LEAVE CHANNEL</button>
  <button class="secondary" onclick="logout()" style="margin-top:auto">LOG OUT</button>
 </aside>
 <div class="chatmain">
  <div class="topbar">
   <strong>MORVEX CHAT</strong>
   <span id="unread"></span>
   <button class="secondary" onclick="clearDraft()">CLEAR MORSE</button>
  </div>
  <div id="chat" class="messages"></div>
  <div class="composer">
   <input id="messageInput" placeholder="Write a message..." autocomplete="off">
   <button class="btn" onclick="sendText()">SEND</button>
  </div>
  <div class="morsebox">
   <div class="morsehead">
    <span>MORSE KEY</span><span id="keyboardStatus">Keyboard mode OFF</span>
   </div>
   <div id="morsePreview" class="preview">Waiting for Morse input...</div>
   <div class="controls">
    <button id="keyButton" class="key">HOLD TO SEND</button>
    <button id="keyboardToggle" class="secondary" onclick="toggleKeyboardMode()">KEYBOARD OFF</button>
    <button class="btn" onclick="sendMorseMessage()">SEND MORSE</button>
   </div>
   <div class="smallnote">Short press = dot. Long press = dash. Spacebar works when keyboard mode is enabled.</div>
  </div>
 </div>
</section>
</main>
</div>

<div id="modal" class="modal hidden">
 <div class="modalbox">
  <div style="display:flex;justify-content:space-between;align-items:center">
   <h2 id="modalTitle">Channels</h2>
   <button class="secondary" onclick="closeModal()">CLOSE</button>
  </div>
  <div id="modalBody"></div>
 </div>
</div>

<script>
const socket=io({autoConnect:false});
let me=null,room=null,keyboardMode=false,spaceDown=false,keyStart=0;
let currentLetter='',morseBuffer='',letterTimer=null,wordTimer=null;
let unread=0,tab='login';
let settings={sound:true,dot:120,dash:360,autoSpace:true,speed:1};

const $=id=>document.getElementById(id);

async function api(url,data){
 const r=await fetch(url,{
  method:'POST',
  headers:{'Content-Type':'application/json'},
  body:JSON.stringify(data||{})
 });
 const j=await r.json();
 if(!r.ok||!j.ok)throw Error(j.error||'Request failed');
 return j;
}

function showAuth(which){
 tab=which;
 $('loginTab').className=which==='login'?'btn':'secondary';
 $('registerTab').className=which==='register'?'btn':'secondary';
 $('authSubmit').textContent=which==='login'?'LOG IN':'CREATE ACCOUNT';
 $('authError').textContent='';
}

async function submitAuth(){
 const button=$('authSubmit');
 button.disabled=true;
 button.textContent='PLEASE WAIT...';

 try{
  const j=await api('/api/'+tab,{
   callsign:$('authCallsign').value.trim().toUpperCase(),
   password:$('authPassword').value,
   remember:$('remember').checked
  });
  me=j.user;
  startApp();
 }catch(e){
  $('authError').textContent=e.message;
 }finally{
  button.disabled=false;
  button.textContent=tab==='login'?'LOG IN':'CREATE ACCOUNT';
 }
}

async function boot(){
 try{
  const r=await fetch('/api/me');
  const j=await r.json();
  if(j.ok){me=j.user;startApp();}
 }catch(e){}
}

function startApp(){
 $('auth').classList.add('hidden');
 $('chatPanel').style.display='grid';
 $('accountTop').classList.remove('hidden');
 socket.connect();
 showRoomChooser();
}

function openModal(title,html){
 $('modalTitle').textContent=title;
 $('modalBody').innerHTML=html;
 $('modal').classList.remove('hidden');
}

function closeModal(){
 $('modal').classList.add('hidden');
}

function showRoomChooser(){
 room=null;
 $('currentRoom').textContent='Choose a channel';
 $('chat').innerHTML='';
 updateMembers([]);

 openModal('MORVEX CHANNELS',`
  <p class="sub">Choose a public channel. No access code is required.</p>
  <div class="label">PUBLIC CHANNELS</div>
  <div class="channel-list">
   ${['CH1','CH2','CH3','CH4','CH5'].map(n=>
    `<button class="btn channel-button" onclick="joinPublicChannel('${n}')">${n}</button>`
   ).join('')}
  </div>
  <div class="label">CUSTOM CHANNEL</div>
  <button class="secondary channel-button" style="width:100%" onclick="joinPublicChannel('CUSTOM')">JOIN CUSTOM</button>
  <div id="roomError" class="error"></div>
 `);
}

function joinPublicChannel(name){
 socket.emit('join_room',{name:name});
}

socket.on('connect',()=>{});
socket.on('connect_error',()=>{});
socket.on('error_message',d=>{
 const e=$('roomError');
 if(e)e.textContent=d.message||'Something went wrong.';
 else alert(d.message||'Something went wrong.');
});

socket.on('joined_room',d=>{
 room=d.room;
 closeModal();
 $('currentRoom').textContent=room;
 $('chat').innerHTML='';
 (d.history||[]).forEach(addMessage);
 updateMembers(d.members||[]);
 $('unread').textContent='';
 unread=0;
 document.title='MORVEX';
});

socket.on('new_message',m=>{
 const atBottom=$('chat').scrollHeight-$('chat').scrollTop-$('chat').clientHeight<30;
 addMessage(m);
 if(!atBottom&&m.callsign!==me.callsign){
  unread++;
  $('unread').textContent=unread+' unread';
  document.title='('+unread+') MORVEX';
 }else{
  unread=0;
  $('unread').textContent='';
 }
});

socket.on('system_message',d=>{
 const el=document.createElement('div');
 el.className='system';
 el.textContent=(d.text||'')+' • '+(d.time||'');
 $('chat').appendChild(el);
 $('chat').scrollTop=$('chat').scrollHeight;
});

socket.on('members_update',updateMembers);

socket.on('room_deleted',()=>{
 room=null;
 showRoomChooser();
});

function addMessage(m){
 const w=document.createElement('div');
 w.className='message';

 const h=document.createElement('div');
 h.className='mhead';

 const n=document.createElement('span');
 n.className='mname';
 n.textContent=m.callsign||'SYSTEM';

 const t=document.createElement('span');
 t.className='mtime';
 t.textContent=m.time||'';

 h.append(n,t);

 const tx=document.createElement('div');
 tx.className='mtext';
 tx.textContent=m.text||'';

 w.append(h,tx);

 if(m.morse){
  const mc=document.createElement('div');
  mc.className='mmorse';
  mc.textContent='MORSE: '+m.morse;
  w.append(mc);
 }

 const tools=document.createElement('div');
 tools.className='msgtools';

 const cp=document.createElement('button');
 cp.className='secondary';
 cp.textContent='COPY';
 cp.onclick=()=>{
  navigator.clipboard.writeText(m.text||m.morse||'')
   .then(()=>cp.textContent='COPIED')
   .catch(()=>cp.textContent='FAILED');
 };

 tools.append(cp);
 w.append(tools);
 $('chat').append(w);
 $('chat').scrollTop=$('chat').scrollHeight;
}

function updateMembers(list){
 $('members').innerHTML='';
 list.forEach(m=>{
  const d=document.createElement('div');
  d.className='member';
  const label=document.createElement('span');
  label.textContent=' '+m.callsign+(m.status?' · '+m.status:'');
  d.append(label);
  $('members').append(d);
 });
}

function sendText(){
 const input=$('messageInput');
 const text=input.value.trim();
 if(!text||!room)return;
 socket.emit('send_message',{type:'text',text});
 input.value='';
}

$('messageInput').addEventListener('keydown',e=>{
 if(e.key==='Enter'){e.preventDefault();sendText();}
});

function leaveRoom(){
 socket.emit('leave_room');
 room=null;
 $('currentRoom').textContent='No channel';
 $('chat').innerHTML='';
 showRoomChooser();
}

function updatePreview(){
 const p=[];
 if(morseBuffer.trim())p.push(morseBuffer.trim());
 if(currentLetter)p.push(currentLetter);
 $('morsePreview').textContent=p.length?p.join(' '):'Waiting for Morse input...';
}

function playTone(duration){
 if(!settings.sound)return;
 try{
  const ctx=new(window.AudioContext||window.webkitAudioContext)();
  const osc=ctx.createOscillator();
  const gain=ctx.createGain();
  osc.type='sine';
  osc.frequency.value=650;
  gain.gain.value=.045;
  osc.connect(gain);
  gain.connect(ctx.destination);
  osc.start();
  osc.stop(ctx.currentTime+duration/1000);
  osc.onended=()=>ctx.close();
 }catch(e){}
}

function startKey(){
 if(!room||spaceDown)return;
 spaceDown=true;
 keyStart=Date.now();
 clearTimeout(letterTimer);
 clearTimeout(wordTimer);
 $('keyButton').classList.add('active');
}

function stopKey(){
 if(!spaceDown)return;
 spaceDown=false;
 const duration=Date.now()-keyStart;
 const symbol=duration<settings.dot*settings.speed?'.':'-';
 currentLetter+=symbol;
 playTone(symbol==='.'?settings.dot:settings.dash);
 $('keyButton').classList.remove('active');
 updatePreview();

 clearTimeout(letterTimer);
 clearTimeout(wordTimer);

 letterTimer=setTimeout(finishLetter,Math.max(350,850/settings.speed));
 if(settings.autoSpace){
  wordTimer=setTimeout(addWordGap,5000);
 }
}

function finishLetter(){
 if(!currentLetter)return;
 morseBuffer+=currentLetter+' ';
 currentLetter='';
 updatePreview();
}

function addWordGap(){
 if(currentLetter)finishLetter();
 morseBuffer=morseBuffer.trimEnd();
 if(morseBuffer&&!morseBuffer.endsWith('/'))morseBuffer+=' / ';
 updatePreview();
}

function clearDraft(){
 clearTimeout(letterTimer);
 clearTimeout(wordTimer);
 currentLetter='';
 morseBuffer='';
 spaceDown=false;
 $('keyButton').classList.remove('active');
 updatePreview();
}

function sendMorseMessage(){
 if(!room)return;
 clearTimeout(letterTimer);
 clearTimeout(wordTimer);
 if(currentLetter)finishLetter();

 const code=morseBuffer.trim();
 if(!code)return;

 socket.emit('send_message',{type:'morse',morse:code});
 clearDraft();
}

$('keyButton').addEventListener('pointerdown',e=>{
 e.preventDefault();
 $('keyButton').setPointerCapture(e.pointerId);
 startKey();
});
$('keyButton').addEventListener('pointerup',e=>{
 e.preventDefault();
 stopKey();
});
$('keyButton').addEventListener('pointercancel',stopKey);
$('keyButton').addEventListener('lostpointercapture',stopKey);

function toggleKeyboardMode(){
 keyboardMode=!keyboardMode;
 $('keyboardStatus').textContent='Keyboard mode '+(keyboardMode?'ON':'OFF');
 $('keyboardToggle').textContent='KEYBOARD '+(keyboardMode?'ON':'OFF');
}

window.addEventListener('keydown',e=>{
 if(e.code!=='Space'||!keyboardMode||!room)return;
 const t=e.target;
 if(t.tagName==='INPUT'||t.tagName==='TEXTAREA')return;
 e.preventDefault();
 if(!e.repeat)startKey();
},true);

window.addEventListener('keyup',e=>{
 if(e.code==='Space'&&spaceDown){
  e.preventDefault();
  stopKey();
 }
},true);

window.addEventListener('blur',()=>{
 if(spaceDown)stopKey();
});

function openAccount(){
 openModal('ACCOUNT',`
  <div class="label">CALLSIGN</div>
  <input id="newCallsign" value="${escapeHtml(me.callsign)}" maxlength="10">
  <div class="label">PROFILE IMAGE URL</div>
  <input id="profileUrl" value="${escapeHtml(me.profile_url||'')}" placeholder="https://...">
  <div class="label">STATUS</div>
  <input id="profileStatus" value="${escapeHtml(me.status||'Online')}" maxlength="40">
  <button class="btn full" onclick="saveProfile()">SAVE PROFILE</button>
  <div class="label">CHANGE PASSWORD</div>
  <input id="oldPassword" type="password" placeholder="Current password">
  <input id="newPassword" type="password" placeholder="New password (8+ characters)">
  <button class="secondary" onclick="changePassword()">CHANGE PASSWORD</button>
  <div id="accountError" class="error"></div>
 `);
}

function escapeHtml(v){
 return String(v||'').replace(/[&<>"']/g,c=>({
  '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'
 }[c]));
}

async function saveProfile(){
 try{
  const j=await api('/api/profile',{
   callsign:$('newCallsign').value.trim().toUpperCase(),
   profile_url:$('profileUrl').value.trim(),
   status:$('profileStatus').value.trim()
  });
  me=j.user;
  closeModal();
 }catch(e){
  $('accountError').textContent=e.message;
 }
}

async function changePassword(){
 try{
  await api('/api/password',{
   old_password:$('oldPassword').value,
   new_password:$('newPassword').value
  });
  $('accountError').textContent='Password updated.';
  $('oldPassword').value='';
  $('newPassword').value='';
 }catch(e){
  $('accountError').textContent=e.message;
 }
}

async function logout(){
 try{await api('/api/logout',{});}catch(e){}
 socket.disconnect();
 location.reload();
}

boot();
</script>
</body>
</html>
"""


@app.route("/")
def index():
    return render_template_string(HTML)


@app.post("/api/register")
def register():
    data = request.get_json(silent=True) or {}
    callsign = str(data.get("callsign", "")).strip().upper()
    password = str(data.get("password", ""))

    if not valid_callsign(callsign):
        return jsonify(
            ok=False,
            error="Callsign must be 3–10 letters or numbers."
        ), 400

    if len(password) < 8:
        return jsonify(
            ok=False,
            error="Password must contain at least 8 characters."
        ), 400

    try:
        with db() as con:
            cur = con.execute(
                """
                INSERT INTO users(callsign,password_hash,created_at)
                VALUES(?,?,?)
                """,
                (callsign, hash_password(password), now())
            )
            uid = cur.lastrowid

    except sqlite3.IntegrityError:
        return jsonify(
            ok=False,
            error="That callsign is already registered."
        ), 409

    session.clear()
    session["user_id"] = uid
    session.permanent = bool(data.get("remember"))

    ensure_channels()

    return jsonify(ok=True, user=current_user())


@app.post("/api/login")
def login():
    data = request.get_json(silent=True) or {}
    callsign = str(data.get("callsign", "")).strip().upper()
    password = str(data.get("password", ""))

    with db() as con:
        user = con.execute(
            "SELECT * FROM users WHERE callsign=?",
            (callsign,)
        ).fetchone()

    if not user or not verify_password(password, user["password_hash"]):
        return jsonify(
            ok=False,
            error="Incorrect callsign or password."
        ), 401

    session.clear()
    session["user_id"] = user["id"]
    session.permanent = bool(data.get("remember"))

    ensure_channels()

    return jsonify(ok=True, user=current_user())


@app.get("/api/me")
def me_api():
    user = current_user()
    if user:
        ensure_channels()
    return jsonify(ok=bool(user), user=user)


@app.post("/api/logout")
def logout_api():
    session.clear()
    return jsonify(ok=True)


@app.post("/api/profile")
@login_required
def profile_api():
    data = request.get_json(silent=True) or {}

    callsign = str(data.get("callsign", "")).strip().upper()
    url = str(data.get("profile_url", "")).strip()
    status = str(data.get("status", "Online")).strip()[:40]

    if not valid_callsign(callsign):
        return jsonify(
            ok=False,
            error="Callsign must be 3–10 letters or numbers."
        ), 400

    if url and (
        not url.startswith("https://")
        or len(url) > 500
    ):
        return jsonify(
            ok=False,
            error="Profile image must be an HTTPS URL."
        ), 400

    try:
        with db() as con:
            con.execute(
                """
                UPDATE users
                SET callsign=?,profile_url=?,status=?
                WHERE id=?
                """,
                (
                    callsign,
                    url,
                    status or "Online",
                    session["user_id"]
                )
            )
    except sqlite3.IntegrityError:
        return jsonify(
            ok=False,
            error="That callsign is already in use."
        ), 409

    return jsonify(ok=True, user=current_user())


@app.post("/api/password")
@login_required
def password_api():
    data = request.get_json(silent=True) or {}
    old = str(data.get("old_password", ""))
    new = str(data.get("new_password", ""))

    with db() as con:
        user = con.execute(
            "SELECT password_hash FROM users WHERE id=?",
            (session["user_id"],)
        ).fetchone()

    if not user or not verify_password(old, user["password_hash"]):
        return jsonify(
            ok=False,
            error="Current password is incorrect."
        ), 400

    if len(new) < 8:
        return jsonify(
            ok=False,
            error="New password must contain at least 8 characters."
        ), 400

    with db() as con:
        con.execute(
            "UPDATE users SET password_hash=? WHERE id=?",
            (hash_password(new), session["user_id"])
        )

    return jsonify(ok=True)


@socketio.on("connect")
def on_connect():
    if not current_user():
        return False
    ensure_channels()


@socketio.on("disconnect")
def on_disconnect():
    leave_current(request.sid)


@socketio.on("join_room")
def join_room_event(data):
    user = current_user()

    if not user:
        emit("error_message", {"message": "Please log in again."})
        return

    ensure_channels()

    data = data or {}
    name = str(data.get("name", "")).strip().upper()

    if name not in FIXED_CHANNELS + [get_custom_channel()]:
        emit("error_message", {"message": "Unknown channel."})
        return

    room = room_by_name(name)

    if not room:
        emit("error_message", {"message": "Channel is not ready yet."})
        return

    join_existing_room(name, user)


def join_existing_room(name, user):
    with lock:
        leave_current(request.sid)
        join_room(name)
        connected[request.sid] = {
            "user_id": user["id"],
            "room": name
        }

    room_data = room_by_name(name)

    with db() as con:
        history = con.execute(
            """
            SELECT callsign,text,morse,created_at
            FROM messages
            WHERE room_id=?
            ORDER BY id DESC LIMIT ?
            """,
            (room_data["id"], MAX_HISTORY)
        ).fetchall()

    history = [
        {
            "callsign": row["callsign"],
            "text": row["text"],
            "morse": row["morse"],
            "time": row["created_at"][11:16]
        }
        for row in reversed(history)
    ]

    emit("joined_room", {
        "room": name,
        "owner": is_owner(user),
        "history": history,
        "members": get_room_members(name)
    })

    socketio.emit(
        "system_message",
        {
            "text": user["callsign"] + " joined the channel.",
            "time": datetime.utcnow().strftime("%H:%M")
        },
        to=name
    )

    broadcast_members(name)


@socketio.on("leave_room")
def leave_room_event():
    leave_current(request.sid)


@socketio.on("send_message")
def send_message(data):
    with lock:
        info = connected.get(request.sid)

    user = current_user()

    if not info or not user:
        emit(
            "error_message",
            {"message": "Join a channel before sending messages."}
        )
        return

    data = data or {}
    kind = data.get("type", "text")

    if kind == "morse":
        morse = str(data.get("morse", "")).strip()

        if (
            not morse
            or len(morse) > 2000
            or not re.fullmatch(r"[.\-/ ]+", morse)
        ):
            emit("error_message", {"message": "Invalid Morse code."})
            return

        text = morse_to_text(morse)

        if not text:
            emit(
                "error_message",
                {"message": "No valid Morse characters found."}
            )
            return

    else:
        text = str(data.get("text", "")).strip()

        if not text or len(text) > 2000:
            return

        morse = text_to_morse(text)

    room_name = info["room"]
    room_data = room_by_name(room_name)

    if not room_data:
        emit("error_message", {"message": "Channel no longer exists."})
        return

    timestamp = now()

    with db() as con:
        con.execute(
            """
            INSERT INTO messages
            (room_id,user_id,callsign,text,morse,created_at)
            VALUES(?,?,?,?,?,?)
            """,
            (
                room_data["id"],
                user["id"],
                user["callsign"],
                text,
                morse,
                timestamp
            )
        )

        con.execute(
            """
            DELETE FROM messages
            WHERE room_id=?
            AND id NOT IN (
                SELECT id FROM messages
                WHERE room_id=?
                ORDER BY id DESC LIMIT ?
            )
            """,
            (room_data["id"], room_data["id"], MAX_HISTORY)
        )

    socketio.emit(
        "new_message",
        {
            "callsign": user["callsign"],
            "text": text,
            "morse": morse,
            "time": timestamp[11:16]
        },
        to=room_name
    )


if __name__ == "__main__":
    print(f"{APP_NAME} running on port {PORT}")
    socketio.run(
        app,
        host="0.0.0.0",
        port=PORT,
        debug=False,
        allow_unsafe_werkzeug=True
    )
