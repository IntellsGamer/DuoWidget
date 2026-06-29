import os
import json
import requests
from dotenv import load_dotenv

load_dotenv()

DISCORD_API = "https://discord.com/api/v10"
CLIENT_ID = os.getenv("DISCORD_CLIENT_ID")
BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN")
CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET")
SUBS_FILE = os.path.join(os.path.dirname(__file__), "data", "subscriptions.json")

if not all([CLIENT_ID, BOT_TOKEN, CLIENT_SECRET]):
    raise SystemExit("Missing DISCORD_CLIENT_ID, DISCORD_BOT_TOKEN, or DISCORD_CLIENT_SECRET in .env")

with open(SUBS_FILE) as f:
    subs = json.load(f)

headers_bot = {
    "Authorization": f"Bot {BOT_TOKEN}",
    "User-Agent": "DiscordBot (https://github.com/discord/discord-api-docs, 1.0.0)",
}

for discord_id, data in list(subs.items()):
    access_token = data.get("access_token")
    duousername = data.get("duousername", "")

    del_url = f"{DISCORD_API}/applications/{CLIENT_ID}/users/{discord_id}/identities/0"
    try:
        r = requests.delete(del_url,
            headers={**headers_bot, "Authorization": f"Bot {data.get('bot_token', BOT_TOKEN)}"},
            timeout=10)
        print(f"[{discord_id}][{duousername}] DELETE {r.status_code}")
    except Exception as e:
        print(f"[{discord_id}][{duousername}] DELETE error: {e}")

    subs.pop(discord_id, None)
    print(f"[{discord_id}][{duousername}] removed from local DB")

with open(SUBS_FILE, "w") as f:
    json.dump({}, f, indent=2)

bots_dir = os.path.join(os.path.dirname(__file__), "data", "bots")
if os.path.isdir(bots_dir):
    for fname in os.listdir(bots_dir):
        if fname.endswith(".json"):
            os.remove(os.path.join(bots_dir, fname))
    print("Removed all bot credential files.")

print("Done. All users cleared.")
