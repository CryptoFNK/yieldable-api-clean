#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Yieldable Sentiment Bot
=======================
A Discord bot that reads chat sentiment and posts context-aware quotes/tips.
(c) 2025 — Built for the Yieldable community.
"""

import os
import re
import json
import random
import datetime
from collections import deque
from typing import Optional, Tuple

import discord
from discord.ext import commands
from dotenv import load_dotenv
from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer

STATE_FILE = "state.json"
CONTENT_FILE = "content.json"

# ------------------------- Load env ----------------------
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise SystemExit("ERROR: Please set BOT_TOKEN in your .env (see .env.example).")

ALLOWED_CHANNEL_IDS = [
    int(cid.strip())
    for cid in os.getenv("CHANNEL_IDS", "").split(",")
    if cid.strip().isdigit()
]

PREFIX = os.getenv("COMMAND_PREFIX", "!")

DEFAULT_THRESHOLD = int(os.getenv("THRESHOLD", "25"))
DEFAULT_COOLDOWN_MIN = int(os.getenv("COOLDOWN_MINUTES", "30"))
DEFAULT_TRIGGER_PROB = float(os.getenv("TRIGGER_PROBABILITY", "0.6"))
DEFAULT_NEG_THRESHOLD = float(os.getenv("NEG_THRESHOLD", "-0.3"))
DEFAULT_POS_THRESHOLD = float(os.getenv("POS_THRESHOLD", "0.4"))
DEFAULT_WINDOW = int(os.getenv("SENTIMENT_WINDOW", "30"))
DEFAULT_INACTIVITY_MIN = int(os.getenv("INACTIVITY_MINUTES", "180"))
DEFAULT_POS_TRIGGER_PROB = float(os.getenv("POS_TRIGGER_PROBABILITY", "0.35"))
DEFAULT_NEG_TRIGGER_PROB = float(os.getenv("NEG_TRIGGER_PROBABILITY", "0.7"))

intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix=PREFIX, intents=intents, help_command=None)

analyzer = SentimentIntensityAnalyzer()

settings = {
    "threshold": DEFAULT_THRESHOLD,
    "cooldown_min": DEFAULT_COOLDOWN_MIN,
    "trigger_prob": DEFAULT_TRIGGER_PROB,
    "neg_threshold": DEFAULT_NEG_THRESHOLD,
    "pos_threshold": DEFAULT_POS_THRESHOLD,
    "window": DEFAULT_WINDOW,
    "inactivity_min": DEFAULT_INACTIVITY_MIN,
    "pos_trigger_prob": DEFAULT_POS_TRIGGER_PROB,
    "neg_trigger_prob": DEFAULT_NEG_TRIGGER_PROB,
}

state = {"counters": {}, "last_post_ts": {}, "last_user_ts": {}, "rolling_scores": {}}
content = {}

DEFAULT_CONTENT = {
    "positive_quotes": ["✨ “Compound interest is the 8th wonder of the world.” — Einstein"],
    "negative_reassurance": ["🔒 Steady > flashy. Consistency and compounding win long-term."],
    "neutral_tips": ["📊 Reinvesting at $200 chunks can accelerate your growth."],
    "humor_lines": ["🍕 Skipping a day of compounding is like skipping free pizza."],
    "educational_tips": ["💡 Daily 0.5% looks small, but compounding turns it into serious momentum."],
    "keyword_triggers": {"scam|rug|ponzi": ["🔍 Always do your own research."]}
}

def now_utc(): return datetime.datetime.now(datetime.timezone.utc)

def minutes_since(dt): return (now_utc() - dt).total_seconds() / 60.0

def channel_allowed(ch): return (not ALLOWED_CHANNEL_IDS) or ch.id in ALLOWED_CHANNEL_IDS

def load_state():
    global state
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        save_state()

def save_state():
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

def load_content():
    global content
    try:
        with open(CONTENT_FILE, "r", encoding="utf-8") as f:
            content = json.load(f)
    except FileNotFoundError:
        content = DEFAULT_CONTENT

def get_last_post_ts(cid):
    iso = state["last_post_ts"].get(str(cid))
    return datetime.datetime.fromisoformat(iso) if iso else None

def set_last_post_now(cid): state["last_post_ts"][str(cid)] = now_utc().isoformat(); save_state()
def set_last_user_now(cid): state["last_user_ts"][str(cid)] = now_utc().isoformat(); save_state()

def bump_counter(cid):
    key = str(cid); state["counters"][key] = state["counters"].get(key, 0) + 1; save_state()
    return state["counters"][key]

def reset_counter(cid): state["counters"][str(cid)] = 0; save_state()

def get_window(cid):
    key = str(cid); dq = deque(state["rolling_scores"].get(key, []), maxlen=settings["window"])
    state["rolling_scores"][key] = list(dq); return dq

def set_window(cid, dq): state["rolling_scores"][str(cid)] = list(dq); save_state()

def analyze_sentiment(text): return analyzer.polarity_scores(re.sub(r"http\S+", "", text))["compound"]

def avg_sentiment(cid):
    dq = get_window(cid); return sum(dq)/len(dq) if dq else 0.0

def in_cooldown(cid):
    last = get_last_post_ts(cid); return last and minutes_since(last) < settings["cooldown_min"]

def choose_message(bucket, sample=""):
    kw = content.get("keyword_triggers", {})
    for pattern, lines in kw.items():
        if re.search(pattern, sample, flags=re.I): return random.choice(lines)
    pool = content.get(bucket, []) if bucket in content else []
    if bucket == "neutral": pool += content.get("humor_lines", []) + content.get("educational_tips", [])
    return random.choice(pool) if pool else None

async def try_post(ch, msg): await ch.send(msg); set_last_post_now(ch.id); reset_counter(ch.id)

def should_trigger_neutral(cid): 
    return state["counters"].get(str(cid),0) >= settings["threshold"] and not in_cooldown(cid) and random.random() <= settings["trigger_prob"]

def should_trigger_sentiment(cid, avg):
    if avg <= settings["neg_threshold"] and not in_cooldown(cid) and random.random() <= settings["neg_trigger_prob"]:
        return True,"negative_reassurance"
    if avg >= settings["pos_threshold"] and not in_cooldown(cid) and random.random() <= settings["pos_trigger_prob"]:
        return True,"positive_quotes"
    return False,""

def should_trigger_inactivity(cid):
    iso = state["last_user_ts"].get(str(cid))
    if not iso: return False
    last_user = datetime.datetime.fromisoformat(iso)
    return not in_cooldown(cid) and minutes_since(last_user) >= settings["inactivity_min"]

@bot.event
async def on_ready():
    load_state(); load_content()
    print(f"✅ Logged in as {bot.user}")

@bot.event
async def on_message(m):
    if m.guild is None or m.author.bot: return
    await bot.process_commands(m)
    if not isinstance(m.channel, discord.TextChannel) or not channel_allowed(m.channel): return
    set_last_user_now(m.channel.id)
    score = analyze_sentiment(m.content); dq = get_window(m.channel.id); dq.append(score); set_window(m.channel.id,dq)
    bump_counter(m.channel.id)
    avg = avg_sentiment(m.channel.id)
    trig,bucket = should_trigger_sentiment(m.channel.id,avg)
    if trig: 
        pick=choose_message(bucket,m.content); 
        if pick: return await try_post(m.channel,pick)
    if should_trigger_neutral(m.channel.id):
        pick=choose_message("neutral",m.content); 
        if pick: return await try_post(m.channel,pick)
    if should_trigger_inactivity(m.channel.id):
        pick=choose_message("neutral",m.content); 
        if pick: return await try_post(m.channel,pick)

bot.run(BOT_TOKEN)
