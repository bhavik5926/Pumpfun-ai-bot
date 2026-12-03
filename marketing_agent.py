import datetime
import json
import os
import time
import uuid
import requests

try:
    from google import genai
except Exception:
    genai = None

SCHEDULE_FILE = os.getenv("X_SCHEDULE_FILE", "x_schedule.json")
TOKEN_CACHE = {
    "access_token": "",
    "refresh_token": "",
    "expires_at": 0.0,
}


def _build_client():
    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key or genai is None:
        return None
    try:
        return genai.Client(api_key=api_key)
    except Exception:
        return None


def _fallback_drafts(topic: str, style: str, link_url: str) -> dict:
    clean_link = f"\n{link_url.strip()}" if link_url and link_url.strip() else ""
    x_post = (
        f"{topic} ({style} vibe) — street energy, real community, "
        f"zero guaranteed promises. DYOR.{clean_link}"
    )[:275]
    tg_post = (
        f"<b>{topic} Update</b>\n"
        f"Vibe: {style}\n"
        f"Naya draft ready hai — share karne se pehle check kar lein. "
        f"(High-risk experiment / DYOR){clean_link}"
    )
    return {"x": x_post, "telegram": tg_post}


def generate_marketing_drafts(
    topic: str = "RICKSHAW",
    style: str = "street-funny",
    link_url: str = "",
) -> dict:
    topic = (topic or "RICKSHAW").strip()
    style = (style or "street-funny").strip()
    link_url = (link_url or "").strip()

    client = _build_client()
    if client is None:
        return _fallback_drafts(topic, style, link_url)

    prompt = f"""
You are a social media copywriter for a community project/token.
Topic/Name: {topic}
Tone/Style: {style}
Optional Link: {link_url if link_url else "None"}

Rules:
1. Never promise guaranteed profits, moon guarantees, or financial advice. Keep it punchy and grounded.
2. Return ONLY valid JSON with two keys: "x" and "telegram".
3. "x" must be <= 260 characters, engaging, clean, with at most 2 relevant hashtags.
4. "telegram" can be 2-4 short lines formatted for Telegram HTML (use <b> or plain text; avoid unsupported HTML tags).
5. If Optional Link is provided and not "None", include it cleanly.
"""
    try:
        resp = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
        )
        raw_text = (getattr(resp, "text", "") or "").strip()
        if raw_text.startswith("```"):
            raw_text = raw_text.strip("`")
            if raw_text.lower().startswith("json"):
                raw_text = raw_text[4:].strip()
        data = json.loads(raw_text)
        x_txt = str(data.get("x") or "").strip()[:275]
        tg_txt = str(data.get("telegram") or "").strip()
        if x_txt and tg_txt:
            return {"x": x_txt, "telegram": tg_txt}
    except Exception:
        pass

    return _fallback_drafts(topic, style, link_url)


def load_schedule() -> list:
    if not os.path.exists(SCHEDULE_FILE):
        return []
    try:
        with open(SCHEDULE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


def save_schedule(items: list):
    try:
        tmp_path = f"{SCHEDULE_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(items[-200:], f, indent=2)
        os.replace(tmp_path, SCHEDULE_FILE)
    except Exception:
        pass


def schedule_x_post(time_hhmm: str, text: str, repeat_daily: bool = True) -> dict:
    t_str = (time_hhmm or "").strip()
    parts = t_str.split(":")
    if len(parts) != 2:
        raise ValueError("Time HH:MM format mein dein, jaise 14:30")
    hh = int(parts[0])
    mm = int(parts[1])
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError("Hour 00-23 aur Minute 00-59 ke beech hona chahiye")

    clean_text = (text or "").strip()[:275]
    if not clean_text:
        raise ValueError("Post text empty nahi hona chahiye")

    slot_str = f"{hh:02d}:{mm:02d}"
    items = load_schedule()
    entry = {
        "id": uuid.uuid4().hex[:6],
        "time": slot_str,
        "text": clean_text,
        "repeat_daily": bool(repeat_daily),
        "active": True,
        "last_posted_date": "",
        "created_ts": int(time.time()),
    }
    items.append(entry)
    save_schedule(items)
    return entry


def list_x_schedule() -> list:
    return load_schedule()


def clear_x_schedule():
    save_schedule([])


def _get_x_access_token(force_refresh: bool = False) -> tuple[str, str]:
    env_tok = (os.getenv("X_USER_TOKEN") or "").strip()
    env_ref = (os.getenv("X_REFRESH_KEY") or "").strip()
    cid = (os.getenv("X_CID") or "").strip()
    csec = (os.getenv("X_CSEC") or "").strip()

    if not TOKEN_CACHE["access_token"] and env_tok:
        TOKEN_CACHE["access_token"] = env_tok
    if not TOKEN_CACHE["refresh_token"] and env_ref:
        TOKEN_CACHE["refresh_token"] = env_ref

    cur_tok = TOKEN_CACHE["access_token"]
    ref_tok = TOKEN_CACHE["refresh_token"]

    if cur_tok and not force_refresh:
        return cur_tok, ""

    if not ref_tok or not cid:
        if cur_tok:
            return cur_tok, ""
        return "", "X_USER_TOKEN set nahi hai"

    try:
        auth_pair = (cid, csec) if csec else None
        payload = {
            "grant_type": "refresh_token",
            "refresh_token": ref_tok,
            "client_id": cid,
        }
        r = requests.post(
            "[https://api.x.com/2/oauth2/token](https://api.x.com/2/oauth2/token)",
            data=payload,
            auth=auth_pair,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=15,
        )
        if r.ok:
            j = r.json()
            new_tok = (j.get("access_token") or "").strip()
            new_ref = (j.get("refresh_token") or ref_tok).strip()
            exp_in = int(j.get("expires_in") or 7200)
            if new_tok:
                TOKEN_CACHE["access_token"] = new_tok
                TOKEN_CACHE["refresh_token"] = new_ref
                TOKEN_CACHE["expires_at"] = time.time() + max(60, exp_in - 60)
                return new_tok, ""
        return "", f"Token refresh failed ({r.status_code}): {r.text[:100]}"
    except Exception as e:
        return "", f"Token refresh error: {e}"


def post_to_x(text: str) -> tuple[bool, str]:
    clean_text = (text or "").strip()[:275]
    if not clean_text:
        return False, "Empty tweet text"

    tok, err = _get_x_access_token(force_refresh=False)
    if not tok:
        return False, err or "X OAuth2 token missing"

    url = "[https://api.x.com/2/tweets](https://api.x.com/2/tweets)"

    def _send(bearer: str):
        return requests.post(
            url,
            headers={
                "Authorization": f"Bearer {bearer}",
                "Content-Type": "application/json",
            },
            json={"text": clean_text},
            timeout=15,
        )

    try:
        r = _send(tok)
        if r.status_code == 401:
            ref_tok, ref_err = _get_x_access_token(force_refresh=True)
            if ref_tok:
                r = _send(ref_tok)
            else:
                return False, ref_err or "401 Unauthorized"

        if r.status_code in (200, 201):
            return True, "Posted on X"
        return False, f"X API {r.status_code}: {r.text[:120]}"
    except Exception as e:
        return False, f"X post error: {e}"


def send_telegram_alert(message: str, chat_id: str = "") -> bool:
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    target_chat = (chat_id or os.getenv("TG_CHAT_ID") or "").strip()
    if not token or not target_chat or not message:
        return False
    try:
        r = requests.post(
            f"[https://api.telegram.org/bot](https://api.telegram.org/bot){token}/sendMessage",
            json={"chat_id": target_chat, "text": message},
            timeout=12,
        )
        return r.ok
    except Exception:
        return False


def run_due_x_slots(chat_id: str = "") -> bool:
    offset_hours = int(os.getenv("TZ_OFFSET_HOURS", "5"))
    offset_mins = int(os.getenv("TZ_OFFSET_MINS", "30"))
    tz = datetime.timezone(datetime.timedelta(hours=offset_hours, minutes=offset_mins))
    now_dt = datetime.datetime.now(tz)
    cur_hm = now_dt.strftime("%H:%M")
    cur_date = now_dt.strftime("%Y-%m-%d")

    items = load_schedule()
    if not items:
        return False

    changed = False
    for item in items:
        if not item.get("active", True):
            continue
        if item.get("time") == cur_hm and item.get("last_posted_date") != cur_date:
            ok, info = post_to_x(item.get("text", ""))
            item["last_posted_date"] = cur_date
            if not item.get("repeat_daily", True):
                item["active"] = False
            changed = True

            if ok:
                send_telegram_alert(
                    f"X Slot [{item['time']}] Posted:\n{item['text']}",
                    chat_id=chat_id,
                )
            else:
                send_telegram_alert(
                    f"X Slot [{item['time']}] Ready ({info}):\n\n{item['text']}",
                    chat_id=chat_id,
                )

    if changed:
        save_schedule(items)
    return changed
