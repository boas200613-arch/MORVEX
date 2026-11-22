
import re
import secrets
from datetime import datetime
from threading import RLock

from flask import Flask, render_template_string, request
from flask_socketio import SocketIO, emit, join_room, leave_room


# =========================================================
# MORVEX
# =========================================================

APP_NAME = "MORVEX"
PORT = 5000
MAX_HISTORY = 100

app = Flask(__name__)
app.config["SECRET_KEY"] = secrets.token_hex(32)

socketio = SocketIO(
    app,
    async_mode="threading",
    cors_allowed_origins=None
)

lock = RLock()

# Rooms and connected users are stored in memory.
# They are cleared when the server is restarted.
rooms = {}
sessions = {}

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

REVERSE_MORSE = {value: key for key, value in MORSE.items()}


# =========================================================
# MORSE FUNCTIONS
# =========================================================

def text_to_morse(text):
    words = []

    for word in text.upper().split():
        letters = []

        for character in word:
            if character in MORSE:
                letters.append(MORSE[character])

        if letters:
            words.append(" ".join(letters))

    return " / ".join(words)


def morse_to_text(code):
    result = []

    for word in code.strip().split("/"):
        decoded_word = []

        for letter in word.strip().split():
            character = REVERSE_MORSE.get(letter)

            if character:
                decoded_word.append(character)

        if decoded_word:
            result.append("".join(decoded_word))

    return " ".join(result)


# =========================================================
# VALIDATION
# =========================================================

def valid_callsign(callsign):
    return bool(re.fullmatch(r"[A-Z0-9]{3,10}", callsign))


def valid_room_name(room_name):
    return bool(re.fullmatch(r"[A-Z0-9_-]{3,24}", room_name))


def valid_access_code(code):
    return 4 <= len(code) <= 64


# =========================================================
# ROOM HELPERS
# =========================================================

def get_members(room_name):
    room = rooms.get(room_name)

    if not room:
        return []

    return sorted(room["members"].values(), key=lambda item: item["callsign"])


def broadcast_members(room_name):
    if room_name not in rooms:
        return

    socketio.emit(
        "members_update",
        get_members(room_name),
        to=room_name
    )


def remove_user(sid):
    session = sessions.pop(sid, None)

    if not session:
        return

    room_name = session["room"]
    callsign = session["callsign"]

    if room_name in rooms:
        rooms[room_name]["members"].pop(sid, None)

        socketio.emit(
            "system_message",
            {
                "text": f"{callsign} disconnected.",
                "time": datetime.now().strftime("%H:%M")
            },
            to=room_name
        )

        broadcast_members(room_name)


def register_user(sid, room_name, callsign):
    sessions[sid] = {
        "room": room_name,
        "callsign": callsign
    }

    rooms[room_name]["members"][sid] = {
        "callsign": callsign
    }

    join_room(room_name)

    socketio.emit(
        "system_message",
        {
            "text": f"{callsign} joined the room.",
            "time": datetime.now().strftime("%H:%M")
        },
        to=room_name
    )

    emit("joined_room", {
        "room": room_name,
        "callsign": callsign,
        "history": rooms[room_name]["history"],
        "members": get_members(room_name)
    })

    broadcast_members(room_name)


# =========================================================
# MAIN PAGE
# =========================================================

HTML = r"""
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>MORVEX</title>

<script src="https://cdn.socket.io/4.8.1/socket.io.min.js"></script>

<style>
* {
    box-sizing: border-box;
    margin: 0;
    padding: 0;
}

html, body {
    position: fixed;
    inset: 0;
    width: 100%;
    height: 100%;
    overflow: hidden !important;
    overscroll-behavior: none;
}

body {
    background: #080d16;
    color: #e8edf5;
    font-family: Arial, sans-serif;
}

button, input {
    font: inherit;
}

button {
    cursor: pointer;
}

#app {
    position: fixed;
    inset: 0;
    display: flex;
    flex-direction: column;
    overflow: hidden;
}

header {
    height: 65px;
    flex-shrink: 0;
    background: #101827;
    border-bottom: 1px solid #253248;
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 0 24px;
}

.logo {
    font-size: 23px;
    font-weight: 800;
    letter-spacing: 4px;
    color: #67b7ff;
}

.header-status {
    color: #8da0b8;
    font-size: 12px;
}

main {
    flex: 1;
    min-height: 0;
    overflow: hidden;
    display: flex;
    justify-content: center;
    padding: 16px;
}

.panel {
    width: 100%;
    max-width: 1100px;
    min-height: 0;
    background: #101827;
    border: 1px solid #253248;
    border-radius: 15px;
    overflow: hidden;
}

#loginPanel {
    max-width: 470px;
    align-self: center;
    height: auto;
    max-height: 100%;
    padding: 25px;
    overflow-y: auto;
}

h1 {
    font-size: 24px;
    margin-bottom: 8px;
}

.subtitle {
    color: #8da0b8;
    font-size: 13px;
    line-height: 1.5;
    margin-bottom: 22px;
}

.section-title {
    color: #67b7ff;
    font-size: 12px;
    font-weight: bold;
    letter-spacing: 1.5px;
    margin: 18px 0 9px;
}

input {
    width: 100%;
    height: 43px;
    background: #080d16;
    border: 1px solid #2b3a50;
    border-radius: 8px;
    padding: 0 12px;
    color: white;
    outline: none;
    margin-bottom: 9px;
}

input:focus {
    border-color: #3899ed;
}

input::placeholder {
    color: #66768c;
}

.primary {
    width: 100%;
    height: 43px;
    background: #2389e5;
    border: 0;
    border-radius: 8px;
    color: white;
    font-weight: bold;
    margin-top: 5px;
}

.primary:hover {
    background: #1476ca;
}

.secondary {
    background: #1b293d;
    border: 1px solid #344861;
    border-radius: 8px;
    color: #dce9f7;
    padding: 10px 13px;
}

.secondary:hover {
    background: #263a54;
}

.error {
    color: #ff7777;
    font-size: 13px;
    margin-top: 12px;
    min-height: 18px;
}

#chatPanel {
    display: none;
    height: 100%;
    grid-template-columns: 220px minmax(0, 1fr);
}

.sidebar {
    min-height: 0;
    background: #0c1421;
    border-right: 1px solid #253248;
    display: flex;
    flex-direction: column;
    padding: 17px;
    gap: 12px;
    overflow: hidden;
}

.room-label {
    color: #8296af;
    font-size: 11px;
    letter-spacing: 1px;
}

.room-name {
    font-size: 18px;
    font-weight: bold;
    overflow-wrap: anywhere;
}

.member-heading {
    margin-top: 16px;
    color: #8296af;
    font-size: 11px;
    letter-spacing: 1px;
}

#members {
    min-height: 0;
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 9px;
}

.member {
    font-size: 13px;
    color: #d5e2f1;
    overflow-wrap: anywhere;
}

.member::before {
    content: "●";
    color: #4bd49a;
    margin-right: 8px;
    font-size: 9px;
}

#leaveButton {
    margin-top: auto;
    flex-shrink: 0;
    width: 100%;
}

.chat-main {
    min-width: 0;
    min-height: 0;
    display: flex;
    flex-direction: column;
    padding: 15px;
    gap: 11px;
    overflow: hidden;
}

.chat-top {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 10px;
    flex-shrink: 0;
}

.chat-title {
    font-size: 18px;
    font-weight: bold;
}

#chat {
    flex: 1;
    min-height: 0;
    overflow-y: auto;
    overflow-x: hidden;
    background: #080d16;
    border: 1px solid #253248;
    border-radius: 10px;
    padding: 12px;
    display: flex;
    flex-direction: column;
    gap: 10px;
}

.message {
    padding: 9px 11px;
    border-radius: 8px;
    background: #142238;
    overflow-wrap: anywhere;
}

.message-header {
    display: flex;
    justify-content: space-between;
    gap: 10px;
    margin-bottom: 5px;
}

.message-name {
    color: #67b7ff;
    font-size: 12px;
    font-weight: bold;
}

.message-time {
    color: #72839a;
    font-size: 11px;
}

.message-text {
    font-size: 14px;
    white-space: pre-wrap;
    line-height: 1.4;
}

.message-morse {
    color: #91b8dc;
    font-family: monospace;
    font-size: 12px;
    margin-top: 5px;
    overflow-wrap: anywhere;
}

.system-message {
    text-align: center;
    color: #8296af;
    font-size: 11px;
    padding: 3px;
}

.composer {
    flex-shrink: 0;
    display: flex;
    gap: 8px;
}

.composer input {
    margin: 0;
    flex: 1;
    min-width: 0;
}

.composer button {
    padding: 0 17px;
}

.morse-panel {
    flex-shrink: 0;
    background: #0c1421;
    border: 1px solid #253248;
    border-radius: 10px;
    padding: 10px;
}

.morse-top {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    margin-bottom: 8px;
}

.morse-heading {
    color: #8da0b8;
    font-size: 11px;
    letter-spacing: 1px;
}

#keyboardStatus {
    color: #f0bd63;
    font-size: 11px;
}

.morse-preview {
    min-height: 25px;
    color: #67b7ff;
    font-family: monospace;
    font-size: 14px;
    overflow-wrap: anywhere;
    margin-bottom: 8px;
}

.morse-controls {
    display: flex;
    align-items: center;
    gap: 8px;
}

#keyButton {
    flex: 1;
    height: 43px;
    background: #183b5b;
    border: 1px solid #327bb5;
    border-radius: 8px;
    color: white;
    font-weight: bold;
    touch-action: none;
    user-select: none;
}

#keyButton.active {
    background: #2389e5;
}

#sendMorse {
    height: 43px;
    padding: 0 13px;
}

#keyboardToggle.active {
    border-color: #2389e5;
    color: #67b7ff;
}

.small-note {
    color: #71849d;
    font-size: 10px;
    margin-top: 7px;
}

@media (max-width: 700px) {
    header {
        height: 55px;
        padding: 0 14px;
    }

    .logo {
        font-size: 19px;
    }

    main {
        padding: 7px;
    }

    #loginPanel {
        padding: 18px;
    }

    #chatPanel {
        grid-template-columns: 115px minmax(0, 1fr);
    }

    .sidebar {
        padding: 9px;
        gap: 8px;
    }

    .room-name {
        font-size: 14px;
    }

    .chat-main {
        padding: 8px;
        gap: 7px;
    }

    .chat-title {
        font-size: 15px;
    }

    .composer button {
        padding: 0 10px;
    }

    .morse-panel {
        padding: 7px;
    }

    #keyButton, #sendMorse {
        height: 38px;
    }

    .secondary {
        padding: 8px;
        font-size: 11px;
    }
}
</style>
</head>

<body>
<div id="app">

<header>
    <div class="logo">MORVEX</div>
    <div class="header-status">MORSE COMMUNICATION NETWORK</div>
</header>

<main>

<section id="loginPanel" class="panel">
    <h1>Welcome to MORVEX</h1>
    <p class="subtitle">
        Create a private room or join an existing room.
        Choose your own callsign to communicate.
    </p>

    <div class="section-title">CALLSIGN</div>
    <input id="callsign" maxlength="10"
        placeholder="Example: BOAS01" autocomplete="off">

    <div class="section-title">CREATE A ROOM</div>
    <input id="createRoomName" maxlength="24"
        placeholder="Room name" autocomplete="off">
    <input id="createRoomCode" type="password"
        value="boas100" placeholder="Room access code">
    <button class="primary" onclick="createRoom()">
        CREATE ROOM
    </button>

    <div class="section-title">JOIN A ROOM</div>
    <input id="joinRoomName" maxlength="24"
        placeholder="Room name" autocomplete="off">
    <input id="joinRoomCode" type="password"
        value="boas100" placeholder="Room access code">
    <button class="primary" onclick="joinRoomRequest()">
        JOIN ROOM
    </button>

    <div id="loginError" class="error"></div>

    <p class="small-note">
        Callsigns must contain 3–10 letters or numbers.
        Room names must contain 3–24 letters, numbers, _ or -.
    </p>
</section>


<section id="chatPanel" class="panel">

    <aside class="sidebar">
        <div class="room-label">CURRENT ROOM</div>
        <div id="currentRoom" class="room-name">---</div>

        <div class="member-heading">CONNECTED USERS</div>
        <div id="members"></div>

        <button id="leaveButton" class="secondary"
            onclick="leaveRoom()">LEAVE ROOM</button>
    </aside>

    <div class="chat-main">

        <div class="chat-top">
            <div class="chat-title">MORVEX CHAT</div>
            <button class="secondary" onclick="clearDraft()">
                CLEAR MORSE
            </button>
        </div>

        <div id="chat"></div>

        <div class="composer">
            <input id="messageInput"
                placeholder="Write a message..."
                autocomplete="off">
            <button class="primary" style="width:auto;margin:0"
                onclick="sendText()">SEND</button>
        </div>

        <div class="morse-panel">
            <div class="morse-top">
                <div class="morse-heading">MORSE KEY</div>
                <div id="keyboardStatus">Keyboard mode OFF</div>
            </div>

            <div id="morsePreview" class="morse-preview">
                Waiting for Morse input...
            </div>

            <div class="morse-controls">
                <button id="keyButton">HOLD TO SEND</button>
                <button id="keyboardToggle" class="secondary"
                    onclick="toggleKeyboardMode()">
                    KEYBOARD OFF
                </button>
                <button id="sendMorse" class="primary"
                    style="width:auto;margin:0"
                    onclick="sendMorseMessage()">SEND MORSE</button>
            </div>

            <div class="small-note">
                Short press = dot. Long press = dash.
                5 seconds without a new press = new word.
                In keyboard mode, use the SPACEBAR.
            </div>
        </div>

    </div>
</section>

</main>
</div>


<script>
const socket = io();

let connected = false;
let currentRoom = null;
let currentCallsign = null;

let keyboardMode = false;
let spaceIsDown = false;

let keyStartTime = 0;
let currentLetter = "";
let morseBuffer = "";

let letterTimer = null;
let wordTimer = null;


// =====================================================
// LOGIN
// =====================================================

function getCallsign() {
    return document.getElementById("callsign")
        .value.trim().toUpperCase();
}

function showError(message) {
    document.getElementById("loginError").textContent = message;
}

function createRoom() {
    const callsign = getCallsign();
    const room = document.getElementById("createRoomName")
        .value.trim().toUpperCase();
    const code = document.getElementById("createRoomCode").value;

    socket.emit("create_room", {
        callsign: callsign,
        room: room,
        code: code
    });
}

function joinRoomRequest() {
    const callsign = getCallsign();
    const room = document.getElementById("joinRoomName")
        .value.trim().toUpperCase();
    const code = document.getElementById("joinRoomCode").value;

    socket.emit("join_room", {
        callsign: callsign,
        room: room,
        code: code
    });
}

socket.on("connect", () => {
    connected = true;
});

socket.on("disconnect", () => {
    connected = false;
    showError("Connection lost. Refresh the page to reconnect.");
});

socket.on("error_message", (data) => {
    showError(data.message || "Something went wrong.");
});

socket.on("joined_room", (data) => {
    currentRoom = data.room;
    currentCallsign = data.callsign;

    document.getElementById("loginPanel").style.display = "none";

    const chatPanel = document.getElementById("chatPanel");
    chatPanel.style.display = "grid";

    document.getElementById("currentRoom").textContent = data.room;

    document.getElementById("chat").innerHTML = "";

    (data.history || []).forEach(addMessage);
    updateMembers(data.members || []);

    showError("");
});


// =====================================================
// CHAT
// =====================================================

function addMessage(message) {
    const chat = document.getElementById("chat");

    const wrapper = document.createElement("div");
    wrapper.className = "message";

    const header = document.createElement("div");
    header.className = "message-header";

    const name = document.createElement("span");
    name.className = "message-name";
    name.textContent = message.callsign || "SYSTEM";

    const time = document.createElement("span");
    time.className = "message-time";
    time.textContent = message.time || "";

    header.appendChild(name);
    header.appendChild(time);

    const text = document.createElement("div");
    text.className = "message-text";
    text.textContent = message.text || "";

    wrapper.appendChild(header);
    wrapper.appendChild(text);

    if (message.morse) {
        const morse = document.createElement("div");
        morse.className = "message-morse";
        morse.textContent = "MORSE: " + message.morse;
        wrapper.appendChild(morse);
    }

    chat.appendChild(wrapper);
    chat.scrollTop = chat.scrollHeight;
}

function addSystemMessage(data) {
    const chat = document.getElementById("chat");

    const element = document.createElement("div");
    element.className = "system-message";
    element.textContent = (data.text || "") +
        "  •  " + (data.time || "");

    chat.appendChild(element);
    chat.scrollTop = chat.scrollHeight;
}

socket.on("new_message", addMessage);
socket.on("system_message", addSystemMessage);

socket.on("members_update", updateMembers);

function updateMembers(members) {
    const container = document.getElementById("members");
    container.innerHTML = "";

    members.forEach(member => {
        const element = document.createElement("div");
        element.className = "member";
        element.textContent = member.callsign;
        container.appendChild(element);
    });
}

function sendText() {
    const input = document.getElementById("messageInput");
    const text = input.value.trim();

    if (!text || !currentRoom) return;

    socket.emit("send_message", {
        type: "text",
        text: text
    });

    input.value = "";
}

document.getElementById("messageInput")
    .addEventListener("keydown", function(event) {
        if (event.key === "Enter") {
            event.preventDefault();
            sendText();
        }
    });

function leaveRoom() {
    socket.emit("leave_room");
    currentRoom = null;
    currentCallsign = null;

    document.getElementById("chatPanel").style.display = "none";
    document.getElementById("loginPanel").style.display = "block";

    clearDraft();
    keyboardMode = false;
    updateKeyboardStatus();
}


// =====================================================
// MORSE COMPOSER
// =====================================================

function updateMorsePreview() {
    const preview = document.getElementById("morsePreview");

    const parts = [];

    if (morseBuffer.trim()) {
        parts.push(morseBuffer.trim());
    }

    if (currentLetter) {
        parts.push(currentLetter);
    }

    preview.textContent = parts.length
        ? parts.join(" ")
        : "Waiting for Morse input...";
}

function startKey() {
    if (!currentRoom || spaceIsDown) return;

    spaceIsDown = true;
    keyStartTime = Date.now();

    clearTimeout(letterTimer);
    clearTimeout(wordTimer);

    document.getElementById("keyButton").classList.add("active");
}

function stopKey() {
    if (!spaceIsDown) return;

    spaceIsDown = false;

    const duration = Date.now() - keyStartTime;

    const symbol = duration < 250 ? "." : "-";

    currentLetter += symbol;

    document.getElementById("keyButton").classList.remove("active");

    updateMorsePreview();

    clearTimeout(letterTimer);
    clearTimeout(wordTimer);

    // Finish the current Morse letter after 850 ms.
    letterTimer = setTimeout(() => {
        finishLetter();
    }, 850);

    // Add a word separator after 5 seconds of silence.
    wordTimer = setTimeout(() => {
        addWordGap();
    }, 5000);
}

function finishLetter() {
    if (!currentLetter) return;

    morseBuffer += currentLetter + " ";
    currentLetter = "";

    updateMorsePreview();
}

function addWordGap() {
    if (currentLetter) {
        finishLetter();
    }

    morseBuffer = morseBuffer.trimEnd();

    if (morseBuffer && !morseBuffer.endsWith("/")) {
        morseBuffer += " / ";
    }

    updateMorsePreview();
}

function clearDraft() {
    clearTimeout(letterTimer);
    clearTimeout(wordTimer);

    currentLetter = "";
    morseBuffer = "";

    spaceIsDown = false;

    document.getElementById("keyButton").classList.remove("active");

    updateMorsePreview();
}

function sendMorseMessage() {
    if (!currentRoom) return;

    clearTimeout(letterTimer);
    clearTimeout(wordTimer);

    if (currentLetter) {
        finishLetter();
    }

    const code = morseBuffer.trim();

    if (!code) return;

    socket.emit("send_message", {
        type: "morse",
        morse: code
    });

    clearDraft();
}


// =====================================================
// ON-SCREEN MORSE KEY
// =====================================================

const keyButton = document.getElementById("keyButton");

keyButton.addEventListener("pointerdown", function(event) {
    event.preventDefault();
    keyButton.setPointerCapture(event.pointerId);
    startKey();
});

keyButton.addEventListener("pointerup", function(event) {
    event.preventDefault();
    stopKey();
});

keyButton.addEventListener("pointercancel", function() {
    stopKey();
});

keyButton.addEventListener("lostpointercapture", function() {
    stopKey();
});


// =====================================================
// SPACEBAR MORSE KEY
// =====================================================

function updateKeyboardStatus() {
    const status = document.getElementById("keyboardStatus");
    const button = document.getElementById("keyboardToggle");

    if (keyboardMode) {
        status.textContent = "Keyboard mode ON";
        button.textContent = "KEYBOARD ON";
        button.classList.add("active");
    } else {
        status.textContent = "Keyboard mode OFF";
        button.textContent = "KEYBOARD OFF";
        button.classList.remove("active");
    }
}

function toggleKeyboardMode() {
    keyboardMode = !keyboardMode;

    if (!keyboardMode && spaceIsDown) {
        stopKey();
    }

    updateKeyboardStatus();
}

window.addEventListener("keydown", function(event) {
    if (event.code !== "Space") return;
    if (!keyboardMode || !currentRoom) return;

    const target = event.target;

    if (
        target.tagName === "INPUT" ||
        target.tagName === "TEXTAREA" ||
        target.isContentEditable
    ) return;

    event.preventDefault();
    event.stopImmediatePropagation();

    if (event.repeat || spaceIsDown) return;

    startKey();
}, true);

window.addEventListener("keyup", function(event) {
    if (event.code !== "Space") return;
    if (!spaceIsDown) return;

    event.preventDefault();
    event.stopImmediatePropagation();

    stopKey();
}, true);

window.addEventListener("blur", function() {
    if (spaceIsDown) {
        stopKey();
    }
});


// =====================================================
// INITIAL STATE
// =====================================================

updateKeyboardStatus();
updateMorsePreview();

</script>
</body>
</html>
"""


@app.route("/")
def index():
    return render_template_string(HTML)


# =========================================================
# SOCKET CONNECTION
# =========================================================

@socketio.on("connect")
def handle_connect():
    pass


@socketio.on("disconnect")
def handle_disconnect():
    with lock:
        remove_user(request.sid)


# =========================================================
# CREATE ROOM
# =========================================================

@socketio.on("create_room")
def handle_create_room(data):
    data = data or {}

    callsign = str(data.get("callsign", "")).strip().upper()
    room_name = str(data.get("room", "")).strip().upper()
    code = str(data.get("code", ""))

    if not valid_callsign(callsign):
        emit("error_message", {
            "message": "Invalid callsign. Use 3–10 letters or numbers."
        })
        return

    if not valid_room_name(room_name):
        emit("error_message", {
            "message": "Invalid room name. Use 3–24 letters, numbers, _ or -."
        })
        return

    if not valid_access_code(code):
        emit("error_message", {
            "message": "Your room access code must contain 4–64 characters."
        })
        return

    with lock:
        if room_name in rooms:
            emit("error_message", {
                "message": "This room already exists. Try joining it instead."
            })
            return

        rooms[room_name] = {
            "code": code,
            "members": {},
            "history": []
        }

        register_user(request.sid, room_name, callsign)


# =========================================================
# JOIN ROOM
# =========================================================

@socketio.on("join_room")
def handle_join_room(data):
    data = data or {}

    callsign = str(data.get("callsign", "")).strip().upper()
    room_name = str(data.get("room", "")).strip().upper()
    code = str(data.get("code", ""))

    if not valid_callsign(callsign):
        emit("error_message", {
            "message": "Invalid callsign. Use 3–10 letters or numbers."
        })
        return

    if not valid_room_name(room_name):
        emit("error_message", {
            "message": "Invalid room name."
        })
        return

    with lock:
        if room_name not in rooms:
            emit("error_message", {
                "message": "Room not found."
            })
            return

        room = rooms[room_name]

        if not secrets.compare_digest(room["code"], code):
            emit("error_message", {
                "message": "Incorrect access code."
            })
            return

        for member in room["members"].values():
            if member["callsign"] == callsign:
                emit("error_message", {
                    "message": "This callsign is already being used in this room."
                })
                return

        # Remove the user from an older room, if necessary.
        remove_user(request.sid)

        register_user(request.sid, room_name, callsign)


# =========================================================
# LEAVE ROOM
# =========================================================

@socketio.on("leave_room")
def handle_leave_room():
    with lock:
        session = sessions.get(request.sid)

        if not session:
            return

        room_name = session["room"]

        leave_room(room_name)
        remove_user(request.sid)


# =========================================================
# SEND MESSAGE
# =========================================================

@socketio.on("send_message")
def handle_send_message(data):
    data = data or {}

    with lock:
        session = sessions.get(request.sid)

        if not session:
            emit("error_message", {
                "message": "Join a room before sending messages."
            })
            return

        room_name = session["room"]
        callsign = session["callsign"]

        message_type = data.get("type", "text")

        if message_type == "morse":
            morse = str(data.get("morse", "")).strip()

            if not morse or len(morse) > 2000:
                return

            if not re.fullmatch(r"[.\-/ ]+", morse):
                emit("error_message", {
                    "message": "Invalid Morse code."
                })
                return

            decoded_text = morse_to_text(morse)

            if not decoded_text:
                emit("error_message", {
                    "message": "No valid Morse characters were found."
                })
                return

            message = {
                "callsign": callsign,
                "text": decoded_text,
                "morse": morse,
                "time": datetime.now().strftime("%H:%M")
            }

        else:
            text = str(data.get("text", "")).strip()

            if not text or len(text) > 2000:
                return

            message = {
                "callsign": callsign,
                "text": text,
                "morse": text_to_morse(text),
                "time": datetime.now().strftime("%H:%M")
            }

        rooms[room_name]["history"].append(message)

        if len(rooms[room_name]["history"]) > MAX_HISTORY:
            rooms[room_name]["history"] = (
                rooms[room_name]["history"][-MAX_HISTORY:]
            )

        socketio.emit(
            "new_message",
            message,
            to=room_name
        )


# =========================================================
# START SERVER
# =========================================================

if __name__ == "__main__":
    print("=" * 45)
    print("              MORVEX")
    print("=" * 45)
    print(f"Open: http://127.0.0.1:{PORT}")
    print("Press CTRL+C to stop the server.")
    print("=" * 45)

    socketio.run(
        app,
        host="127.0.0.1",
        port=PORT,
        debug=False,
        allow_unsafe_werkzeug=True
    )
