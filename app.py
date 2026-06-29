import os
import json
import time
import secrets
import threading
import requests
from datetime import datetime, timezone
from flask import Flask, render_template, request, redirect, session, url_for, flash
from dotenv import load_dotenv
from werkzeug.middleware.proxy_fix import ProxyFix

load_dotenv()

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_for=1)
app.config.update(
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=False,
    SESSION_COOKIE_HTTPONLY=True,
)


@app.after_request
def add_security_headers(resp):
    resp.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    return resp

SECRET_KEY_FILE = os.path.join(os.path.dirname(__file__), ".secret_key")
if os.path.exists(SECRET_KEY_FILE):
    with open(SECRET_KEY_FILE) as f:
        app.secret_key = f.read().strip()
else:
    app.secret_key = secrets.token_hex(64)
    with open(SECRET_KEY_FILE, "w") as f:
        f.write(app.secret_key)

# Central app credentials (for authentication only)
CLIENT_ID = os.getenv("DISCORD_CLIENT_ID")
CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET")
BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN")
REDIRECT_URI = os.getenv("REDIRECT_URI", "https://duobot.intells.qzz.io/callback")
TURNSTILE_SITE_KEY = os.getenv("TURNSTILE_SITE_KEY", "")
TURNSTILE_SECRET_KEY = os.getenv("TURNSTILE_SECRET_KEY", "")
DISCORD_API = "https://discord.com/api/v10"
BASE_URL = REDIRECT_URI.rsplit("/", 1)[0]  # https://duobot.intells.qzz.io

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
SUBS_FILE = os.path.join(DATA_DIR, "subscriptions.json")
BOTS_DIR = os.path.join(DATA_DIR, "bots")
CALLBACK_MAP_FILE = os.path.join(DATA_DIR, "callback_map.json")
os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(BOTS_DIR, exist_ok=True)


# ─── Persistence Helpers ─────────────────────────────────────────────────────

def load_json(path, default=None):
    if not os.path.exists(path):
        return default or {}
    with open(path) as f:
        return json.load(f)

def save_json(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=2)


# Subscriptions (widget data per user)
def load_subs():
    data = load_json(SUBS_FILE, {})
    migrated = False
    for k, v in list(data.items()):
        if isinstance(v, str):
            data[k] = {"username": v}
            migrated = True
    if migrated:
        save_subs(data)
    return data

def save_subs(subs):
    save_json(SUBS_FILE, subs)


# Bot credentials per user (data/bots/{discord_user_id}.json)
def load_bot_creds(discord_user_id):
    path = os.path.join(BOTS_DIR, f"{discord_user_id}.json")
    return load_json(path) if os.path.exists(path) else None

def save_bot_creds(discord_user_id, creds):
    save_json(os.path.join(BOTS_DIR, f"{discord_user_id}.json"), creds)

def delete_bot_creds(discord_user_id):
    path = os.path.join(BOTS_DIR, f"{discord_user_id}.json")
    if os.path.exists(path):
        os.remove(path)


# Callback hash → discord_user_id mapping (persistent, disk-based)
# This maps a unique hash to a Discord user ID, so each user has their OWN
# callback URL like /callback/user_<hash> that only responds to their OAuth.
# The hash is generated once and stored forever on disk.
def get_or_create_callback_hash(discord_user_id):
    """
    Each user gets ONE permanent callback hash.
    Generated on first setup, stored in callback_map.json forever.
    The callback URL /callback/user_<hash> will only accept OAuth for THIS user.
    """
    cb_map = load_json(CALLBACK_MAP_FILE, {})

    # Check if this user already has a hash
    for cb_hash, uid in cb_map.items():
        if uid == discord_user_id:
            return cb_hash

    # Generate a new hash
    cb_hash = secrets.token_hex(16)
    cb_map[cb_hash] = discord_user_id
    save_json(CALLBACK_MAP_FILE, cb_map)
    return cb_hash

def get_user_id_from_callback_hash(cb_hash):
    """Look up which user owns this callback hash."""
    cb_map = load_json(CALLBACK_MAP_FILE, {})
    return cb_map.get(cb_hash)

def get_callback_url_for_user(discord_user_id):
    """Get the unique callback URL for a user."""
    cb_hash = get_or_create_callback_hash(discord_user_id)
    return f"{BASE_URL}/callback/user_{cb_hash}"


# Rate limiting
from functools import wraps
_rate_limit = {}
_RATE_WINDOW = 30

def rate_limit(scope):
    def decorator(f):
        @wraps(f)
        def wrapper(*a, **kw):
            ip = request.headers.get("CF-Connecting-IP") or request.remote_addr or "unknown"
            now = time.time()
            last = _rate_limit.get(scope, {}).get(ip, 0)
            if now - last < _RATE_WINDOW:
                is_xhr = request.headers.get("X-Requested-With") == "XMLHttpRequest"
                if is_xhr or request.path.startswith("/api/"):
                    return {"error": f"Please wait {_RATE_WINDOW}s between requests"}, 429
                flash(f"Please wait {_RATE_WINDOW}s between updates.", "error")
                return redirect(url_for("dashboard"))
            return f(*a, **kw)
        return wrapper
    return decorator

def record_rate_limit(scope):
    ip = request.headers.get("CF-Connecting-IP") or request.remote_addr or "unknown"
    _rate_limit.setdefault(scope, {})[ip] = time.time()

# Initialize subs file
if not os.path.exists(SUBS_FILE):
    save_json(SUBS_FILE, {})

DUOLINGO_API = "https://www.duolingo.com/2017-06-30/users"

def fetch_duolingo(username):
    r = requests.get(f"{DUOLINGO_API}?username={username}", headers={"User-Agent": "Mozilla/5.0"})
    if not r.ok:
        return None
    data = r.json()
    users = data.get("users", [])
    if not users:
        return None
    u = users[0]
    return {
        "streak": u.get("streak", 0),
        "totalXp": u.get("totalXp", 0),
        "creationDate": u.get("creationDate"),
    }

def fmt_date(ts):
    d = datetime.fromtimestamp(ts, tz=timezone.utc)
    return f"{d.month}/{d.day}/{d.year}"

def verify_turnstile(token):
    if not TURNSTILE_SECRET_KEY:
        return True
    try:
        r = requests.post("https://challenges.cloudflare.com/turnstile/v0/siteverify", data={
            "secret": TURNSTILE_SECRET_KEY,
            "response": token,
        })
        return r.json().get("success", False)
    except Exception:
        return False


def push_to_discord(discord_user_id, payload_data, override_bot_token=None, override_client_id=None):
    """Push widget data to Discord using the user's own bot if available, falling back to central bot."""
    uname = payload_data.get("username", "")
    if uname and not uname.startswith("@"):
        uname = "@" + uname
    payload = {
        "username": uname,
        "data": {
            "dynamic": [
                {"type": 1, "name": "best_combo", "value": payload_data.get("best_combo", "0")},
                {"type": 1, "name": "xp_count", "value": payload_data.get("xp_count", "0")},
                {"type": 1, "name": "friends_count", "value": payload_data.get("friends_count", "0")},
                {"type": 1, "name": "since_when_account", "value": payload_data.get("since_when_account", "")},
                {"type": 1, "name": "win_streak", "value": payload_data.get("win_streak", "0")},
            ]
        },
    }

    bot_token = override_bot_token or BOT_TOKEN
    client_id = override_client_id or CLIENT_ID

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bot {bot_token}",
        "User-Agent": "DiscordBot (https://github.com/discord/discord-api-docs, 1.0.0)",
    }
    url = f"{DISCORD_API}/applications/{client_id}/users/{discord_user_id}/identities/0/profile"
    try:
        resp = requests.patch(url, json=payload, headers=headers)
        return resp.ok, resp.text
    except Exception as e:
        return False, str(e)


def verify_bot_credentials(bot_token, client_id):
    """Verify that a bot token + client_id are valid and paired correctly."""
    try:
        r = requests.get(f"{DISCORD_API}/users/@me", headers={
            "Authorization": f"Bot {bot_token}",
            "User-Agent": "DiscordBot (byob-verifier/1.0)",
        })
        if not r.ok:
            return False, "Bot token is invalid or unauthorized."

        bot_user = r.json()
        bot_app_id = bot_user.get("id", "")

        r2 = requests.get(f"{DISCORD_API}/applications/{client_id}", headers={
            "Authorization": f"Bot {bot_token}",
            "User-Agent": "DiscordBot (byob-verifier/1.0)",
        })
        if not r2.ok:
            return False, "Client ID doesn't match the bot token, or the bot can't access it."

        app_info = r2.json()
        app_bot_id = app_info.get("bot", {}).get("id", "")

        if bot_app_id != app_bot_id and app_bot_id:
            return False, "Client ID's bot doesn't match the provided bot token."

        return True, "Bot credentials are valid!"
    except Exception as e:
        return False, f"Error verifying credentials: {str(e)}"


def get_user_bot_creds(discord_user_id):
    """Get bot credentials — returns (client_id, bot_token) or (CLIENT_ID, BOT_TOKEN) as fallback."""
    creds = load_bot_creds(discord_user_id)
    if creds and creds.get("bot_token") and creds.get("client_id"):
        return creds["client_id"], creds["bot_token"]
    return CLIENT_ID, BOT_TOKEN


# Background updater
def background_updater():
    while True:
        time.sleep(600)
        subs = load_subs()
        for discord_id, data in list(subs.items()):
            if not data.get("activated"):
                continue
            try:
                duo_username = data.get("username", "")
                duo = fetch_duolingo(duo_username) if duo_username else None
                if duo:
                    data["win_streak"] = str(duo["streak"])
                    data["xp_count"] = str(duo["totalXp"])
                    data["since_when_account"] = fmt_date(duo["creationDate"])

                client_id, bot_token = get_user_bot_creds(discord_id)
                push_to_discord(discord_id, data,
                    override_bot_token=bot_token,
                    override_client_id=client_id)
            except Exception:
                pass

threading.Thread(target=background_updater, daemon=True).start()


# ═══════════════════════════════════════════════════════════════════════════════
# ROUTES
# ═══════════════════════════════════════════════════════════════════════════════

@app.route("/")
def index():
    user = session.get("user")
    oauth_url = (
        f"https://discord.com/oauth2/authorize"
        f"?client_id={CLIENT_ID}"
        f"&response_type=code"
        f"&redirect_uri={REDIRECT_URI}"
        f"&scope=openid+sdk.social_layer"
    )
    return render_template("index.html", user=user, oauth_url=oauth_url)


@app.route("/setup")
def setup():
    """BYOB setup page."""
    user = session.get("user")
    if not user:
        flash("Please connect with Discord first.", "error")
        return redirect(url_for("index"))

    # Generate the user's unique callback URL so they can add it to their app
    callback_url = get_callback_url_for_user(user["id"])

    return render_template("setup.html", user=user, callback_url=callback_url)


@app.route("/api/verify-bot", methods=["POST"])
@rate_limit("verify_bot")
def api_verify_bot():
    """Verify user's bot credentials and store temporarily until OAuth completes."""
    user = session.get("user")
    if not user:
        return {"error": "Not authenticated"}, 401

    data = request.get_json(silent=True) or request.form
    bot_token = (data.get("bot_token") or "").strip()
    client_id = (data.get("client_id") or "").strip()
    client_secret = (data.get("client_secret") or "").strip()

    if not bot_token or not client_id or not client_secret:
        return {"valid": False, "message": "All fields are required."}, 400

    valid, msg = verify_bot_credentials(bot_token, client_id)
    if valid:
        # Store in session temporarily until OAuth callback completes
        session["pending_bot_creds"] = {
            "bot_token": bot_token,
            "client_id": client_id,
            "client_secret": client_secret,
        }
        session.modified = True

    record_rate_limit("verify_bot")
    return {"valid": valid, "message": msg}


@app.route("/authorize-bot")
def authorize_bot():
    """
    Redirect user to Discord OAuth using THEIR bot.
    Uses the user's unique callback URL (/callback/user_<hash>) as redirect_uri.
    This way, Discord will redirect back to THEIR callback, and we know exactly
    which user + which bot it belongs to — without needing state parameter.
    """
    user = session.get("user")
    if not user:
        flash("Please connect with Discord first.", "error")
        return redirect(url_for("index"))

    pending = session.get("pending_bot_creds")
    if not pending:
        flash("Please verify your bot credentials first.", "error")
        return redirect(url_for("setup"))

    # Get the user's unique, persistent callback URL
    callback_url = get_callback_url_for_user(user["id"])

    # Save the pending bot creds associated with this user, keyed by their callback hash
    # so the callback handler can retrieve them without state param
    cb_hash = callback_url.rsplit("user_", 1)[1]
    pending_data = load_json(os.path.join(DATA_DIR, "pending_bots.json"), {})
    pending_data[cb_hash] = {
        "discord_user_id": user["id"],
        "client_id": pending["client_id"],
        "client_secret": pending["client_secret"],
        "bot_token": pending["bot_token"],
    }
    save_json(os.path.join(DATA_DIR, "pending_bots.json"), pending_data)

    oauth_url = (
        f"https://discord.com/oauth2/authorize"
        f"?client_id={pending['client_id']}"
        f"&response_type=code"
        f"&redirect_uri={callback_url}"
        f"&scope=openid+sdk.social_layer"
    )
    return redirect(oauth_url)


@app.route("/callback/user_<cb_hash>")
def callback_unique(cb_hash):
    """
    UNIQUE per-user callback.
    Each user has their own URL: /callback/user_<hash>
    
    This URL is generated ONCE per user and stored forever in callback_map.json.
    When Discord redirects here after OAuth, we:
    1. Look up which user owns this hash
    2. Retrieve their pending bot credentials
    3. Exchange the code using THEIR bot's client_id/client_secret
    4. Verify the returned user matches the owner
    5. Save their bot credentials permanently on disk
    
    If the wrong user tries to use this callback, it's rejected.
    """
    code = request.args.get("code")

    if not code:
        flash("Authorization failed: no code received.", "error")
        return redirect(url_for("index"))

    # Which user owns this callback URL?
    owner_user_id = get_user_id_from_callback_hash(cb_hash)
    if not owner_user_id:
        flash("Invalid callback URL.", "error")
        return redirect(url_for("index"))

    # Retrieve pending bot credentials for this callback hash
    pending_data = load_json(os.path.join(DATA_DIR, "pending_bots.json"), {})
    bot_config = pending_data.pop(cb_hash, None)
    save_json(os.path.join(DATA_DIR, "pending_bots.json"), pending_data)

    if not bot_config:
        # If no pending data (e.g. they already completed setup before),
        # try using already-saved credentials
        existing = load_bot_creds(owner_user_id)
        if existing:
            flash("Your bot was already configured. You can use the dashboard.", "success")
            # Set session for this user if not already set
            user_info_resp = requests.get(
                f"{DISCORD_API}/users/@me",
                headers={"Authorization": f"Bot {existing['bot_token']}"},
            )
            if user_info_resp.ok:
                bot_user = user_info_resp.json()
                # Check if they already have a session, if not redirect to login
                if not session.get("user"):
                    return redirect(url_for("index"))
                session["user"]["bot_configured"] = True
                session.modified = True
                return redirect(url_for("dashboard"))
        flash("No pending bot setup found. Please go through the setup again.", "error")
        return redirect(url_for("setup"))

    # Exchange the authorization code using the USER's bot credentials
    data = {
        "client_id": bot_config["client_id"],
        "client_secret": bot_config["client_secret"],
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": f"{BASE_URL}/callback/user_{cb_hash}",
        "scope": "openid sdk.social_layer",
    }
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    r = requests.post(f"{DISCORD_API}/oauth2/token", data=data, headers=headers)
    if not r.ok:
        flash(f"Token exchange with your bot failed: {r.text}", "error")
        return redirect(url_for("setup"))

    token_data = r.json()
    access_token = token_data["access_token"]

    # Verify the authenticated user matches the owner of this callback URL
    user_resp = requests.get(
        f"{DISCORD_API}/users/@me",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    if not user_resp.ok:
        flash("Failed to verify identity with your bot.", "error")
        return redirect(url_for("setup"))

    oauth_user = user_resp.json()
    if oauth_user["id"] != owner_user_id:
        flash(
            f"User mismatch! This callback URL ({cb_hash[:8]}...) belongs to Discord user "
            f"{owner_user_id}, but you logged in as {oauth_user['id']}. "
            f"Each user has their own unique callback URL — use yours.",
            "error"
        )
        return redirect(url_for("setup"))

    # Save bot credentials permanently on disk
    save_bot_creds(owner_user_id, {
        "client_id": bot_config["client_id"],
        "client_secret": bot_config["client_secret"],
        "bot_token": bot_config["bot_token"],
    })

    # Clear pending session data
    session.pop("pending_bot_creds", None)
    if session.get("user"):
        session["user"]["bot_configured"] = True
        session.modified = True

    flash("Bot configured successfully! You can now set up your widget.", "success")
    return redirect(url_for("dashboard"))


@app.route("/callback")
def callback_fallback():
    """
    Fallback login callback — used by the CENTRAL app for authentication only.
    New users start here: they log in with the central app, get their Discord ID,
    then set up BYOB with their unique callback URL.
    """
    code = request.args.get("code")
    if not code:
        flash("Authorization failed: no code received.", "error")
        return redirect(url_for("index"))

    data = {
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "scope": "openid sdk.social_layer",
    }
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    r = requests.post(f"{DISCORD_API}/oauth2/token", data=data, headers=headers)
    if not r.ok:
        flash(f"Token exchange failed: {r.text}", "error")
        return redirect(url_for("index"))

    token_data = r.json()
    access_token = token_data["access_token"]

    user_resp = requests.get(
        f"{DISCORD_API}/users/@me",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    if not user_resp.ok:
        flash("Failed to fetch user info.", "error")
        return redirect(url_for("index"))

    user = user_resp.json()
    session["user"] = user
    session["access_token"] = access_token
    session["refresh_token"] = token_data.get("refresh_token")

    # Check if this user already has bot credentials saved
    existing_creds = load_bot_creds(user["id"])
    if existing_creds:
        session["user"]["bot_configured"] = True
        session.modified = True

    flash("Connected to Discord!", "success")
    return redirect(url_for("dashboard"))


@app.route("/api/duolingo/<username>")
@rate_limit("fetch")
def api_duolingo(username):
    data = fetch_duolingo(username)
    if not data:
        return {"error": "User not found"}, 404
    record_rate_limit("fetch")
    return data


@app.route("/dashboard")
def dashboard():
    user = session.get("user")
    if not user:
        flash("Please connect with Discord first.", "error")
        return redirect(url_for("index"))
    subs = load_subs()
    user_data = subs.get(user["id"], {})
    if isinstance(user_data, str):
        user_data = {"username": user_data}
    subscription_username = user_data.get("username", "")
    stats = {
        "win_streak": user_data.get("win_streak", ""),
        "xp_count": user_data.get("xp_count", ""),
        "friends_count": user_data.get("friends_count", ""),
        "best_combo": user_data.get("best_combo", ""),
        "since_when_account": user_data.get("since_when_account", ""),
    }
    updated = session.pop("just_updated", False)
    show_widget_guide = session.pop("show_widget_guide", False)
    is_activated = bool(user_data.get("activated"))

    has_bot = bool(load_bot_creds(user["id"]))
    if has_bot:
        session["user"]["bot_configured"] = True
    bot_configured = session.get("user", {}).get("bot_configured", False)

    return render_template("dashboard.html",
        user=user,
        subscription_username=subscription_username,
        stats=stats,
        updated=updated,
        turnstile_site_key=TURNSTILE_SITE_KEY,
        is_activated=is_activated,
        show_widget_guide=show_widget_guide,
        bot_configured=bot_configured)


@app.route("/update", methods=["POST"])
@rate_limit("update")
def update():
    user = session.get("user")
    if not user:
        return {"error": "Not authenticated"}, 401

    discord_user_id = user["id"]

    # Require bot to be configured before allowing widget updates
    bot_creds = load_bot_creds(discord_user_id)
    if not bot_creds:
        is_xhr = request.headers.get("X-Requested-With") == "XMLHttpRequest"
        if is_xhr:
            return {"success": False, "message": "You must set up your own bot first. Go to Bot Setup."}, 403
        flash("You must set up your own bot first before updating the widget.", "error")
        return redirect(url_for("setup"))

    client_id, bot_token = get_user_bot_creds(discord_user_id)

    is_xhr = request.headers.get("X-Requested-With") == "XMLHttpRequest"

    subs = load_subs()
    existing = subs.get(discord_user_id, {})
    activated = bool(existing.get("activated"))

    if not activated:
        turnstile_token = request.form.get("cf-turnstile-response", "")
        if not verify_turnstile(turnstile_token):
            if is_xhr:
                return {"success": False, "message": "Captcha verification failed."}, 400
            flash("Captcha verification failed. Please try again.", "error")
            return redirect(url_for("dashboard"))

    duo_username = request.form.get("duolingo_username", "").strip()
    duo_data = fetch_duolingo(duo_username) if duo_username else None

    if duo_username and not duo_data:
        if is_xhr:
            return {"success": False, "message": "Could not fetch Duolingo data."}, 400
        flash("Could not fetch Duolingo data — check the username.", "error")
        return redirect(url_for("dashboard"))

    if duo_data:
        win_streak = str(duo_data["streak"])
        xp_count = str(duo_data["totalXp"])
        since_when = fmt_date(duo_data["creationDate"])
    else:
        win_streak = request.form.get("win_streak", "0")
        xp_count = request.form.get("xp_count", "0")
        since_when = request.form.get("since_when_account", "")

    friends_count = request.form.get("friends_count", "0")
    best_combo = request.form.get("best_combo", "0")

    for field, label in [(friends_count, "Friends Count"), (best_combo, "Best Combo")]:
        try:
            val = int(field)
            if val < 0:
                raise ValueError
        except (ValueError, TypeError):
            if is_xhr:
                return {"success": False, "message": f"{label} must be 0 or more."}, 400
            flash(f"{label} must be 0 or more.", "error")
            return redirect(url_for("dashboard"))

    friends_count = str(int(friends_count))
    best_combo = str(int(best_combo))

    display_name = user.get("global_name") or user.get("username", "")
    payload_data = {
        "username": duo_username or display_name,
        "win_streak": win_streak,
        "xp_count": xp_count,
        "friends_count": friends_count,
        "best_combo": best_combo,
        "since_when_account": since_when,
    }

    ok, text = push_to_discord(
        discord_user_id, payload_data,
        override_bot_token=bot_token,
        override_client_id=client_id
    )

    entry = {
        "username": duo_username,
        "win_streak": win_streak,
        "xp_count": xp_count,
        "friends_count": friends_count,
        "best_combo": best_combo,
        "since_when_account": since_when,
    }

    first_time = ok and not activated
    entry["activated"] = ok
    subs[discord_user_id] = entry
    save_subs(subs)

    if ok:
        record_rate_limit("update")
        if is_xhr:
            return {"success": True, "message": "Widget updated successfully!", "show_guide": first_time}
        flash("Widget updated successfully! Auto-refresh every 10min.", "success")
        session["just_updated"] = True
        if first_time:
            session["show_widget_guide"] = True
    else:
        if is_xhr:
            return {"success": False, "message": f"Discord API error: {text}"}, 400
        flash(f"Failed to update widget: {text}", "error")

    return redirect(url_for("dashboard"))


@app.route("/api/bot-status")
def api_bot_status():
    user = session.get("user")
    if not user:
        return {"configured": False}, 401
    creds = load_bot_creds(user["id"])
    return {"configured": bool(creds)}


@app.route("/reset-bot", methods=["POST"])
@rate_limit("reset_bot")
def reset_bot():
    user = session.get("user")
    if not user:
        return {"error": "Not authenticated"}, 401

    delete_bot_creds(user["id"])
    session.get("user", {}).pop("bot_configured", None)
    session.pop("pending_bot_creds", None)
    session.modified = True

    record_rate_limit("reset_bot")
    flash("Bot configuration removed. You can set up a new one.", "info")
    return redirect(url_for("setup"))


@app.route("/logout", methods=["POST"])
@rate_limit("logout")
def logout():
    user = session.get("user")
    access_token = session.get("access_token")

    if user:
        discord_user_id = user["id"]
        client_id, bot_token = get_user_bot_creds(discord_user_id)

        na_payload = {
            "username": "N/A",
            "win_streak": "N/A",
            "xp_count": "N/A",
            "friends_count": "N/A",
            "best_combo": "N/A",
            "since_when_account": "N/A",
        }
        push_to_discord(discord_user_id, na_payload,
            override_bot_token=bot_token,
            override_client_id=client_id)

        subs = load_subs()
        subs.pop(discord_user_id, None)
        save_subs(subs)

        creds = load_bot_creds(discord_user_id)
        if creds:
            revoke_client_id = creds["client_id"]
            revoke_client_secret = creds["client_secret"]
        else:
            revoke_client_id = CLIENT_ID
            revoke_client_secret = CLIENT_SECRET

        if access_token:
            try:
                requests.post(
                    "https://discord.com/api/oauth2/token/revoke",
                    data={
                        "token": access_token,
                        "token_type_hint": "access_token",
                    },
                    auth=(revoke_client_id, revoke_client_secret),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
            except Exception:
                pass

    record_rate_limit("logout")
    session.clear()
    return redirect(url_for("index"))


if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)