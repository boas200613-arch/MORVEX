# MORVEX

MORVEX is a Flask + Flask-SocketIO Morse chat application with accounts, rooms, access codes, invite-only rooms, stored message history, profile settings, and Morse controls.

## Files
- `morsechat.py` — complete application
- `requirements.txt` — Python dependencies
- `Procfile` — Render start command

## Run locally
1. Install Python 3.10+.
2. Run `pip install -r requirements.txt`.
3. Set a stable secret key (recommended): `MORVEX_SECRET_KEY`.
4. Run `python morsechat.py`.
5. Open `http://127.0.0.1:5000`.

## Render deployment
- Build command: `pip install -r requirements.txt`
- Start command: `gunicorn --workers 1 --threads 100 --bind 0.0.0.0:$PORT morsechat:app`
- Set `MORVEX_SECRET_KEY` to a long random secret in Render Environment.
- Set `MORVEX_DB_PATH` to a path on a Render Persistent Disk if you want SQLite data to survive redeploys/restarts. Without persistent storage, the SQLite database may be lost when the service filesystem is replaced.

## Notes
The app hashes account passwords and room access codes. Use unique passwords and do not share private information in rooms. Invite-only rooms use an invite token; share it only with intended participants. This is an early-stage project, not a security-audited end-to-end encrypted messenger. A profile picture is stored as an HTTPS image URL, not uploaded to the server.
