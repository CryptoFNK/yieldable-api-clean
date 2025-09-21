# yieldable_monitor.py — RPC-only USDT monitor using receipts (incl. EOA→USDT→MAIN direct transfers)
import os
import json
import time
import logging
import asyncio
from typing import Dict, List, Tuple, Optional
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from web3 import Web3
from web3.middleware import geth_poa_middleware

import discord
from discord.ext import commands, tasks

# ====================== Setup & Config ======================
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[logging.FileHandler("bsc_monitor.log"), logging.StreamHandler()],
)
logger = logging.getLogger("bsc_monitor")

# Optional .env
try:
    from dotenv import load_dotenv  # type: ignore
    load_dotenv()
except Exception:
    pass

# --- ENV (Discord + runtime) ---
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
GUILD_ID = int(os.getenv("GUILD_ID", "0") or 0)
CHANNEL_ID = int(os.getenv("CHANNEL_ID", "0") or 0)
YF_THUMB_URL = os.getenv("YF_THUMB_URL", "").strip()

POLL_SECONDS = int(os.getenv("POLL_SECONDS", "30"))
STATE_FILE = os.getenv("STATE_FILE", "monitor_state.json")
LOCAL_TZ = os.getenv("LOCAL_TZ", "Europe/Amsterdam")
CONFIRMATIONS = int(os.getenv("CONFIRMATIONS", "8"))
BLOCKS_PER_TICK = int(os.getenv("BLOCKS_PER_TICK", "30"))
START_TAIL_BLOCKS = int(os.getenv("START_TAIL_BLOCKS", "900"))

def _as_bool(s: Optional[str], default: bool) -> bool:
    if s is None: return default
    s = s.strip().lower()
    return s in ("1","true","yes","y","on")

MIN_NOTIFY_USDT = float(os.getenv("MIN_NOTIFY_USDT", "0"))
NOTIFY_INTERNAL_TO_MAIN = _as_bool(os.getenv("NOTIFY_INTERNAL_TO_MAIN", "1"), True)
NOTIFY_INTERNAL_BETWEEN = _as_bool(os.getenv("NOTIFY_INTERNAL_BETWEEN", "0"), False)

# BSC RPC (with rotation)
BSC_RPC_URLS = [u.strip() for u in os.getenv("BSC_RPC_URLS",
    "https://bsc-dataseed.binance.org/,https://bsc-dataseed1.defibit.io/,https://bsc-dataseed1.ninicoin.io/"
).split(",") if u.strip()]

# USDT on BSC (Binance-Peg USDT, 18 decimals)
USDT_CONTRACT = Web3.to_checksum_address(os.getenv("USDT_CONTRACT",
    "0x55d398326f99059fF775485246999027B3197955"))
USDT_DECIMALS = int(os.getenv("USDT_DECIMALS", "18"))

# --- Token sanity ---
def _mask(tok: str, keep: int = 6) -> str:
    if not tok or len(tok) <= keep * 2:
        return "***"
    return tok[:keep] + "…" + tok[-keep:]

def _looks_like_discord_bot_token(tok: Optional[str]) -> bool:
    if not tok:
        return False
    parts = tok.split(".")
    return len(parts) == 3 and all(parts)

if not DISCORD_TOKEN or not _looks_like_discord_bot_token(DISCORD_TOKEN):
    logger.error("Bad or missing DISCORD_TOKEN. Use the Bot token (Bot, not user).")
    logger.error(f"Token preview: {_mask(DISCORD_TOKEN or '')}")
    raise SystemExit(1)
logger.info(f"Using Discord token: {_mask(DISCORD_TOKEN)}  (len={len(DISCORD_TOKEN)})")

# ====================== Wallets (names → address) ======================
CONTRACTS: Dict[str, str] = {
    "Yieldable Contract": "0x0d252f554cC011D89416414b815d7707bB23cF14",
    "Operations Wallet": "0x903dF903CD3fafFC32beAf78127ca5193DFCadce",
    "Developer Wallet": "0xbacCDa0DD59D5121ed13c85c802dD03D12382a6E",
    "Marketing Wallet": "0xDd0dE6583E49e2a9890a0da010Ec1036965f71f5",
    "Investments Wallet": "0xC43fA4F44E58C3e01e6148242eBdFDff920B02cC",
    "Treasury Wallet": "0x0Baf38dC7FcA07A58c64F657ffCcB471da1DE0a4",
    "Support Wallet": "0xE42F3A5c4e0b73a026e70e65A17DAf78F0e4E24c",  # ✅ check: 42 chars, hex
    "Finance Wallet (V2)": "0x1900cf423cD5a69340A6482979DdA0da29Ce9093",
    "Data Wallet": "0xa722cDBEC2be4ce92B83f403e3924bEb344AFe5B",
}
for name, addr in CONTRACTS.items():
    assert isinstance(addr, str) and addr.startswith("0x") and len(addr) == 42, f"[CONFIG] {name}: bad address '{addr}'"
CONTRACTS_CS = {n: Web3.to_checksum_address(a) for n, a in CONTRACTS.items()}
ADDR2NAME = {a.lower(): n for n, a in CONTRACTS_CS.items()}
MAIN_CONTRACT = CONTRACTS_CS["Yieldable Contract"]
MAIN_CONTRACT_L = MAIN_CONTRACT.lower()
MONITORED_SET = {a.lower() for a in CONTRACTS_CS.values()}

# ====================== Web3 (RPC rotation) ======================
class RotatingWeb3:
    def __init__(self, urls: List[str]):
        assert urls, "No RPC URLs configured"
        self.urls = urls
        self.idx = 0
        self.w3 = None
        self.connect()

    def connect(self):
        for _ in range(len(self.urls)):
            url = self.urls[self.idx]
            w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 12}))
            w3.middleware_onion.inject(geth_poa_middleware, layer=0)
            if w3.is_connected():
                self.w3 = w3
                logger.info(f"Connected to BSC RPC ({url})")
                return
            self.idx = (self.idx + 1) % len(self.urls)
        raise SystemExit("Could not connect to any BSC RPC")

    def rotate(self, reason: str = ""):
        old = self.urls[self.idx]
        self.idx = (self.idx + 1) % len(self.urls)
        self.connect()
        logger.warning(f"Rotated RPC → {self.urls[self.idx]} (reason={reason}) from {old}")

rw3 = RotatingWeb3(BSC_RPC_URLS)
w3 = rw3.w3

# Minimal ERC20 ABI for balanceOf
USDT_ABI = [{
    "constant": True,
    "inputs": [{"name": "_owner", "type": "address"}],
    "name": "balanceOf",
    "outputs": [{"name": "balance", "type": "uint256"}],
    "type": "function",
}]
usdt_contract = w3.eth.contract(address=USDT_CONTRACT, abi=USDT_ABI)

# ====================== Discord ======================
intents = discord.Intents.default()
intents.guilds = True
intents.message_content = True
bot = commands.Bot(
    command_prefix="/",
    intents=intents,
    heartbeat_timeout=60,
    guild_ready_timeout=5,
    reconnect=True
)

# ====================== State ======================
contract_balances: Dict[str, float] = {n: 0.0 for n in CONTRACTS_CS}
balance_history: Dict[str, List[Tuple[float, float]]] = {n: [] for n in CONTRACTS_CS}
last_seen_hash: Dict[str, Dict[str, bool]] = {}  # bucket(lower addr) → { "txhash:logIndex|xfer": True }
scan_from_block = 0
BASELINE_READY = False

def load_state():
    global scan_from_block, last_seen_hash, BASELINE_READY
    try:
        with open(STATE_FILE, "r") as f:
            data = json.load(f)
        scan_from_block = int(data.get("scan_from_block", 0) or 0)
        last_seen_hash = {k: {h: True for h in v} for k, v in data.get("last_seen_hash", {}).items()}
        BASELINE_READY = bool(data.get("baseline_ready", False))
        logger.info(f"Loaded state from {STATE_FILE}")
    except Exception:
        scan_from_block = 0
        last_seen_hash = {}
        BASELINE_READY = False
        logger.info("State not found; will seed at tip")

def save_state():
    try:
        out = {
            "scan_from_block": scan_from_block,
            "last_seen_hash": {k: list(v.keys()) for k, v in last_seen_hash.items()},
            "baseline_ready": BASELINE_READY,
        }
        with open(STATE_FILE, "w") as f:
            json.dump(out, f)
    except Exception as e:
        logger.warning(f"Failed to save state: {e}")

# ====================== Helpers (embed deps) ======================
def fmt_usd(v: float, digits: int = 2) -> str:
    if abs(v) >= 1_000_000_000: return f"${v/1_000_000_000:.2f}B"
    if abs(v) >= 1_000_000:     return f"${v/1_000_000:.2f}M"
    if abs(v) >= 10_000:        return f"${v:,.0f}"
    return f"${v:,.{digits}f}"

def badge(text: str) -> str:
    return f"`{text}`"

def name_or_addr(addr_cs: str) -> str:
    n = ADDR2NAME.get(addr_cs.lower())
    if n:
        return f"[**{n}**](https://bscscan.com/address/{addr_cs})"
    return f"[`{addr_cs[:6]}…{addr_cs[-4:]}`](https://bscscan.com/address/{addr_cs})"

def ts_to_local_string(unix_ts: int) -> str:
    try:
        tz = ZoneInfo(LOCAL_TZ)
    except Exception:
        tz = timezone.utc
    dt = datetime.fromtimestamp(unix_ts, tz=tz)
    return dt.strftime("%Y-%m-%d %H:%M (%Z)")

async def get_all_balances() -> Dict[str, float]:
    out: Dict[str, float] = {}
    loop = asyncio.get_running_loop()
    for name, addr in CONTRACTS_CS.items():
        try:
            bal = await loop.run_in_executor(None, lambda a=addr: usdt_contract.functions.balanceOf(a).call())
            out[name] = float(bal) / (10 ** USDT_DECIMALS)
        except Exception as e:
            logger.error(f"balanceOf error for {name}: {e}")
            out[name] = contract_balances.get(name, 0.0)
        await asyncio.sleep(0)
    now = time.time()
    for n, v in out.items():
        contract_balances[n] = v
        balance_history[n].append((now, v))
        if len(balance_history[n]) > 100:
            balance_history[n] = balance_history[n][-100:]
    return out

# ====================== Old embed (unchanged) ======================
def embed_color(kind: str, amount: float) -> int:
    def _clamp(x, lo, hi): return max(lo, min(hi, x))
    def _lerp(c1, c2, t):
        r1,g1,b1=(c1>>16)&255,(c1>>8)&255,c1&255
        r2,g2,b2=(c2>>16)&255,(c2>>8)&255,c2&255
        r=int(r1+(r2-r1)*t); g=int(g1+(g2-g1)*t); b=int(b1+(b2-b1)*t)
        return (r<<16)|(g<<8)|b
    scale = _clamp(amount/250_000.0, 0.0, 1.0)
    if kind == "deposit":
        return _lerp(0x1ABC9C, 0x2ECC71, scale)
    return _lerp(0xE67E22, 0xE74C3C, scale)

def make_embed(kind: str,
               from_addr_cs: str,
               to_addr_cs: str,
               amount: float,
               tx_hash: str,
               block_number: int,
               tx_ts: int,
               balances: Dict[str, float],
               deltas: Dict[str, float]) -> discord.Embed:

    is_deposit = (kind == "deposit")
    icon = "🟢" if is_deposit else "🔴"
    action = "Deposit to Yieldable Contract" if is_deposit else "Withdrawal"
    color = embed_color(kind, amount)

    title = f"{icon} {action}"
    amount_line = f"**{fmt_usd(amount)}** {'received' if is_deposit else 'sent'}"
    embed = discord.Embed(
        title=title,
        description=f"{amount_line}\n\n━━━━━━━━━━━━━━━",
        color=color,
        timestamp=discord.utils.utcnow(),
    )

    if YF_THUMB_URL:
        embed.set_author(name="Yieldable Futures • BSC Monitor", icon_url=YF_THUMB_URL)
        embed.set_thumbnail(url=YF_THUMB_URL)

    route = f"{name_or_addr(from_addr_cs)} → {name_or_addr(to_addr_cs)}"
    tag_kind = (
        badge("EOA→MAIN") if (is_deposit and to_addr_cs.lower() == MAIN_CONTRACT_L and from_addr_cs.lower() not in MONITORED_SET)
        else (badge("MONITORED→EXT") if not is_deposit else badge("TRANSFER"))
    )
    embed.add_field(
        name="🧭 Route",
        value=f"{route}\n{tag_kind} {badge(f'Block {block_number}')} {badge('BSC • USDT')}",
        inline=False,
    )

    short_hash = f"{tx_hash[:10]}…{tx_hash[-8:]}"
    tx_link = f"[{short_hash}](https://bscscan.com/tx/{tx_hash})"
    ts_line = f"🕒 **Time:** {ts_to_local_string(tx_ts)}"
    meta = f"{ts_line}\n🧾 **Tx:** {tx_link}"
    embed.add_field(name="🔎 Details", value=meta, inline=False)

    items = [(n, v, deltas.get(n, 0.0)) for n, v in balances.items() if n != "Yieldable Contract"]
    items.sort(key=lambda x: x[1], reverse=True)
    medals = {0: "🥇", 1: "🥈", 2: "🥉"}

    total_now = sum(v for _, v, _ in items)
    embed.add_field(name="📊 Total (excl. main)", value=f"**{fmt_usd(total_now,0)}**\n{badge('no trend yet')}", inline=False)

    def wallet_line(name: str, bal: float, delta: float, medal: str = "") -> str:
        addr = CONTRACTS_CS[name]
        title = f"{medal} [**{name}**](https://bscscan.com/address/{addr})" if medal else f"[**{name}**](https://bscscan.com/address/{addr})"
        base = fmt_usd(bal, digits=0)
        d_int = int(round(delta))
        if d_int != 0:
            arrow = "▲" if delta > 0 else "▼"
            sign = "+" if d_int > 0 else "-"
            return f"{title}\n{base} · {arrow} {badge(f'{sign}${abs(d_int):,}')}"
        return f"{title}\n{base}"

    row = []
    for idx, (n, v, d) in enumerate(items):
        medal = medals.get(idx, "")
        row.append(("​", wallet_line(n, v, d, medal), True))
        if len(row) == 2:
            for n2, v2, i2 in row:
                embed.add_field(name=n2, value=v2, inline=i2)
            row = []
    if row:
        for n2, v2, i2 in row:
            embed.add_field(name=n2, value=v2, inline=i2)

    footer_pills = " ".join([badge("Live"), badge("RPC receipts"), badge("EOA filter")])
    embed.set_footer(text=footer_pills)
    return embed

# ====================== Receipt-based scanner ======================
TRANSFER_SIG = Web3.keccak(text="Transfer(address,address,uint256)").hex()
TRANSFER_METHOD = "0xa9059cbb"  # transfer(address,uint256)

def _topic_to_addr(topic) -> str:
    s = topic if isinstance(topic, str) else Web3.to_hex(topic)
    return Web3.to_checksum_address("0x" + s[-40:])

def _as_int_hex(x) -> int:
    if isinstance(x, int): return x
    if isinstance(x, str) and x.startswith("0x"): return int(x, 16)
    if hasattr(x, "hex"): return int(Web3.to_hex(x), 16)
    return int(x)

async def _get_block(bn: int):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: w3.eth.get_block(bn, full_transactions=True))

async def _get_block_ts(block_number: int) -> int:
    blk = await _get_block(block_number)
    return int(blk["timestamp"])

async def _fetch_receipt(txh):
    loop = asyncio.get_running_loop()
    tries = 0
    while True:
        try:
            return await loop.run_in_executor(None, lambda: w3.eth.get_transaction_receipt(txh))
        except Exception:
            tries += 1
            if tries >= 2:
                rw3.rotate(f"receipt {txh}")
                tries = 0
            await asyncio.sleep(0.2)

def _classify(frm_l: str, to_l: str) -> Optional[str]:
    if to_l == MAIN_CONTRACT_L:
        if frm_l in MONITORED_SET:
            return "deposit" if NOTIFY_INTERNAL_TO_MAIN else None
        else:
            return "deposit"
    if (frm_l in MONITORED_SET) and (to_l not in MONITORED_SET):
        return "withdrawal"
    if (frm_l in MONITORED_SET) and (to_l in MONITORED_SET):
        return "internal" if NOTIFY_INTERNAL_BETWEEN else None
    return None

def _bucket_for_dedup(frm_l: str, to_l: str) -> str:
    return MAIN_CONTRACT_L if to_l == MAIN_CONTRACT_L else frm_l

async def collect_events_in_blocks(from_block: int, to_block: int) -> List[dict]:
    if to_block < from_block:
        return []
    events: List[dict] = []
    loop = asyncio.get_running_loop()

    for bn in range(from_block, to_block + 1):
        # get block with txs (rotate on failure)
        tries = 0
        while True:
            try:
                blk = await _get_block(bn)
                break
            except Exception:
                tries += 1
                if tries >= 2:
                    rw3.rotate(f"block {bn}")
                    tries = 0
                await asyncio.sleep(0.2)

        ts = int(blk["timestamp"])
        txs = blk["transactions"] or []

        for tx in txs:
            try:
                tx_to = tx["to"]
                tx_from = tx["from"]
                ip = tx.get("input") or ""

                # ----- Case A: any tx to USDT -----
                if tx_to and tx_to.lower() == USDT_CONTRACT.lower():
                    # Fast filter on input: transfer(address,uint256)
                    if ip and ip.startswith(TRANSFER_METHOD) and len(ip) >= 138:
                        to_hex = "0x" + ip[34:74]
                        amt_hex = "0x" + ip[74:138]
                        dest = Web3.to_checksum_address(to_hex)
                        amt = int(amt_hex, 16)
                        frm_l, to_l = tx_from.lower(), dest.lower()
                        kind = _classify(frm_l, to_l)
                        if kind and (amt / (10 ** USDT_DECIMALS)) > MIN_NOTIFY_USDT:
                            # optional: confirm success via receipt (and for dedup key)
                            rec = await _fetch_receipt(tx["hash"])
                            if rec and rec.get("status", 1) == 1:
                                key = f"{Web3.to_hex(rec['transactionHash'])}:xfer"
                                bucket = _bucket_for_dedup(frm_l, to_l)
                                last_seen_hash.setdefault(bucket, {})
                                if key in last_seen_hash[bucket]:
                                    continue
                                last_seen_hash[bucket][key] = True
                                events.append({
                                    "kind": kind,
                                    "from": Web3.to_checksum_address(tx_from),
                                    "to": Web3.to_checksum_address(dest),
                                    "amount": amt / (10 ** USDT_DECIMALS),
                                    "hash": Web3.to_hex(rec["transactionHash"]),
                                    "block": bn,
                                    "ts": ts,
                                })
                    # If not transfer(), ignore; most other USDT methods zijn approvals etc.

                # ----- Case B: tx to MAIN (proxy) → parse receipt USDT logs -----
                elif tx_to and tx_to.lower() == MAIN_CONTRACT_L:
                    rec = await _fetch_receipt(tx["hash"])
                    if not rec or not rec.get("logs"):
                        continue
                    for lg in rec["logs"]:
                        if lg["address"].lower() != USDT_CONTRACT.lower():
                            continue
                        topics = [t if isinstance(t, str) else Web3.to_hex(t) for t in lg["topics"]]
                        if not topics or topics[0].lower() != TRANSFER_SIG.lower():
                            continue
                        frm = _topic_to_addr(topics[1])
                        to = _topic_to_addr(topics[2])
                        amt = int(Web3.to_hex(lg["data"]), 16)
                        frm_l, to_l = frm.lower(), to.lower()
                        kind = _classify(frm_l, to_l)
                        if not kind:
                            continue
                        amt_u = amt / (10 ** USDT_DECIMALS)
                        if amt_u <= MIN_NOTIFY_USDT:
                            continue
                        key = f"{Web3.to_hex(rec['transactionHash'])}:{_as_int_hex(lg['logIndex'])}"
                        bucket = _bucket_for_dedup(frm_l, to_l)
                        last_seen_hash.setdefault(bucket, {})
                        if key in last_seen_hash[bucket]:
                            continue
                        last_seen_hash[bucket][key] = True
                        events.append({
                            "kind": kind,
                            "from": Web3.to_checksum_address(frm),
                            "to": Web3.to_checksum_address(to),
                            "amount": amt_u,
                            "hash": Web3.to_hex(rec["transactionHash"]),
                            "block": int(rec["blockNumber"]),
                            "ts": ts,
                        })

                # ----- Case C: tx from MONITORED to outside via any contract (extra safety) -----
                elif tx_from and tx_from.lower() in MONITORED_SET and tx_to and tx_to.lower() == USDT_CONTRACT.lower():
                    # (covered by Case A when transfer()) — kept for clarity
                    pass

            except Exception:
                continue

    if events:
        events.sort(key=lambda e: (e["block"], e["hash"]))
        logger.info(f"Collected {len(events)} events in {from_block}-{to_block}")
    else:
        logger.info(f"No events in {from_block}-{to_block}")
    return events

# ====================== Core tick ======================
async def _get_channel() -> Optional[discord.abc.Messageable]:
    ch = bot.get_channel(CHANNEL_ID)
    if ch:
        return ch
    try:
        ch = await bot.fetch_channel(CHANNEL_ID)
        return ch
    except Exception as e:
        logger.error(f"Cannot fetch Discord channel {CHANNEL_ID}: {e}")
        return None

async def process_range_and_notify(from_block: int, to_block: int):
    events = await collect_events_in_blocks(from_block, to_block)
    if not events:
        return

    prev_bal = contract_balances.copy()
    curr_bal = await get_all_balances()
    deltas = {k: curr_bal.get(k, 0.0) - prev_bal.get(k, 0.0) for k in curr_bal}

    ch = await _get_channel()
    if not ch:
        logger.error("Discord channel not found")
        return

    for ev in events:
        kind = "deposit" if ev["kind"] == "deposit" else "withdrawal"
        emb = make_embed(
            kind=kind,
            from_addr_cs=ev["from"],
            to_addr_cs=ev["to"],
            amount=ev["amount"],
            tx_hash=ev["hash"],
            block_number=ev["block"],
            tx_ts=ev["ts"],
            balances=curr_bal,
            deltas=deltas,
        )
        try:
            await ch.send(embed=emb)
            logger.info(f"Posted {kind} {ev['amount']:.2f} USDT @ block {ev['block']} {ev['hash']}")
        except Exception as e:
            logger.error(f"Discord send failed: {e}")

async def process_tick():
    global scan_from_block
    latest = int(w3.eth.block_number)
    safe_latest = max(0, latest - CONFIRMATIONS)

    if scan_from_block <= 0 or scan_from_block > safe_latest:
        scan_from_block = max(1, safe_latest - START_TAIL_BLOCKS)
        logger.info(f"Seeded scan_from_block={scan_from_block} (safe_latest={safe_latest})")

    if scan_from_block > safe_latest:
        return

    to_block = min(safe_latest, scan_from_block + BLOCKS_PER_TICK - 1)
    await process_range_and_notify(scan_from_block, to_block)
    scan_from_block = to_block + 1
    save_state()

# ====================== Slash Commands ======================
@bot.tree.command(name="check_balances", description="Check balances of all monitored wallets")
async def cmd_check_balances(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    balances = await get_all_balances()
    total_ex_main = sum(v for n, v in balances.items() if n != "Yieldable Contract")

    embed = discord.Embed(
        title="💰 Yieldable Balances",
        description="Current balances (excl. main total shown below)\n\n━━━━━━━━━━━━━━━",
        color=0x3498DB,
        timestamp=discord.utils.utcnow(),
    )
    if YF_THUMB_URL:
        embed.set_thumbnail(url=YF_THUMB_URL)

    items = [(n, v) for n, v in balances.items() if n != "Yieldable Contract"]
    items.sort(key=lambda x: x[1], reverse=True)
    medals = {0: "🥇", 1: "🥈", 2: "🥉"}

    def wallet_line(name: str, bal: float, medal: str = "") -> str:
        addr = CONTRACTS_CS[name]
        title = f"{medal} [**{name}**](https://bscscan.com/address/{addr})" if medal else f"[**{name}**](https://bscscan.com/address/{addr})"
        return f"{title}\n{fmt_usd(bal,0)}"

    row=[]
    for idx,(n,v) in enumerate(items):
        medal = medals.get(idx, "")
        row.append(("​", wallet_line(n,v,medal), True))
        if len(row)==2:
            for a,b,i in row: embed.add_field(name=a, value=b, inline=i)
            row=[]
    if row:
        for a,b,i in row: embed.add_field(name=a, value=b, inline=i)

    embed.add_field(name="📊 Total (excl. main)", value=f"**{fmt_usd(total_ex_main,0)}**", inline=False)
    embed.set_footer(text="Yieldable Futures")
    await interaction.followup.send(embed=embed, ephemeral=False)

@bot.tree.command(name="tx", description="Force scan current block window now")
async def cmd_tx(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    await process_tick()
    await interaction.followup.send("✅ Scanned and posted (if new).", ephemeral=True)

@bot.tree.command(name="debug_status", description="Show scanner status (window, latest block)")
async def cmd_debug_status(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    latest = int(w3.eth.block_number)
    safe_latest = max(0, latest - CONFIRMATIONS)
    await interaction.followup.send(
        f"🧪 scan_from_block={scan_from_block} | safe_latest={safe_latest} | BLOCKS_PER_TICK={BLOCKS_PER_TICK} | internal_to_main={NOTIFY_INTERNAL_TO_MAIN} | internal_between={NOTIFY_INTERNAL_BETWEEN}",
        ephemeral=True
    )

@bot.tree.command(name="debug_probe", description="Probe last N blocks for deposit/withdraw/internal (no post)")
async def cmd_debug_probe(interaction: discord.Interaction, last_blocks: int = 400):
    await interaction.response.defer(ephemeral=True, thinking=True)
    latest = int(w3.eth.block_number)
    safe_latest = max(0, latest - CONFIRMATIONS)
    to_block = safe_latest
    from_block = max(1, to_block - max(1, last_blocks) + 1)
    evs = await collect_events_in_blocks(from_block, to_block)
    dep = sum(1 for e in evs if e["kind"] == "deposit")
    wdr = sum(1 for e in evs if e["kind"] == "withdrawal")
    intr = sum(1 for e in evs if e["kind"] == "internal")
    await interaction.followup.send(
        f"🧪 {from_block}-{to_block}: events={len(evs)} | deposit={dep} | withdrawal={wdr} | internal={intr}",
        ephemeral=True
    )

@bot.tree.command(name="test_notify", description="Post a dummy tx embed to verify Discord delivery")
async def cmd_test_notify(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    balances = await get_all_balances()
    deltas = {k: 0.0 for k in balances}
    now = int(time.time())
    fake_tx = "0x" + "dead"*16
    emb = make_embed(
        kind="deposit",
        from_addr_cs="0x000000000000000000000000000000000000dEaD",
        to_addr_cs=str(MAIN_CONTRACT),
        amount=123.45,
        tx_hash=fake_tx,
        block_number=int(w3.eth.block_number),
        tx_ts=now,
        balances=balances,
        deltas=deltas,
    )
    ch = await _get_channel()
    if not ch:
        await interaction.followup.send("Kanaal niet gevonden (check CHANNEL_ID & rechten).", ephemeral=True)
        return
    await ch.send(embed=emb)
    await interaction.followup.send("✅ Testembed gepost.", ephemeral=True)

@bot.tree.command(name="catch_up_live", description="Fast-forward near tip to start posting immediately")
async def cmd_catch_up_live(interaction: discord.Interaction, blocks: int = 720):
    await interaction.response.defer(ephemeral=True)
    global scan_from_block
    latest = int(w3.eth.block_number)
    safe_latest = max(0, latest - CONFIRMATIONS)
    blocks = max(1, int(blocks))
    new_start = max(1, safe_latest - blocks + 1)
    old = scan_from_block
    scan_from_block = new_start
    save_state()
    await interaction.followup.send(
        f"⏩ Pointer: {old} → {scan_from_block} (safe_latest={safe_latest}, window={blocks}).",
        ephemeral=True
    )

@bot.tree.command(name="set_scan_from", description="Manually set the scanner start block")
async def cmd_set_scan_from(interaction: discord.Interaction, block: int):
    await interaction.response.defer(ephemeral=True)
    global scan_from_block
    scan_from_block = max(1, int(block))
    save_state()
    latest = int(w3.eth.block_number)
    safe_latest = max(0, latest - CONFIRMATIONS)
    await interaction.followup.send(
        f"📍 scan_from_block set to {scan_from_block} (safe_latest={safe_latest}).",
        ephemeral=True
    )
# plak dit onder je andere slash-commands in yieldable_monitor.py

@bot.tree.command(name="post_tx", description="Decode a single tx hash and post if it's a deposit/withdrawal")
async def cmd_post_tx(interaction: discord.Interaction, txhash: str):
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        rec = await _fetch_receipt(txhash)
        if not rec or not rec.get("logs"):
            await interaction.followup.send("Geen logs of receipt.", ephemeral=True); return
        blk = int(rec["blockNumber"])
        ts = int((await _get_block(blk))["timestamp"])
        found = False

        for lg in rec["logs"]:
            if lg["address"].lower() != USDT_CONTRACT.lower(): 
                continue
            topics = [t if isinstance(t, str) else Web3.to_hex(t) for t in lg["topics"]]
            if not topics or topics[0].lower() != TRANSFER_SIG.lower():
                continue
            frm = Web3.to_checksum_address("0x" + topics[1][-40:])
            to  = Web3.to_checksum_address("0x" + topics[2][-40:])
            amt = int(Web3.to_hex(lg["data"]), 16) / (10**USDT_DECIMALS)
            kind = _classify(frm.lower(), to.lower())
            if not kind or amt <= MIN_NOTIFY_USDT:
                continue

            prev_bal = contract_balances.copy()
            curr_bal = await get_all_balances()
            deltas = {k: curr_bal.get(k, 0.0) - prev_bal.get(k, 0.0) for k in curr_bal}

            emb = make_embed(
                kind="deposit" if kind=="deposit" else "withdrawal",
                from_addr_cs=frm,
                to_addr_cs=to,
                amount=amt,
                tx_hash=Web3.to_hex(rec["transactionHash"]),
                block_number=blk,
                tx_ts=ts,
                balances=curr_bal,
                deltas=deltas,
            )
            ch = await _get_channel()
            if not ch:
                await interaction.followup.send("Kanaal niet gevonden.", ephemeral=True); return
            await ch.send(embed=emb)
            found = True

        if not found:
            await interaction.followup.send("Tx bevat geen relevante USDT transfers voor jullie set.", ephemeral=True)
        else:
            await interaction.followup.send("✅ Gepost.", ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"Fout: {e}", ephemeral=True)


# ====================== Monitor Loop ======================
@tasks.loop(seconds=POLL_SECONDS)
async def monitor_loop():
    try:
        await process_tick()
    except Exception as e:
        logger.error(f"Error in monitor loop: {e}", exc_info=True)

@monitor_loop.before_loop
async def before_monitor():
    await bot.wait_until_ready()
    await get_all_balances()
    global BASELINE_READY
    BASELINE_READY = True
    save_state()
    logger.info("Baseline ready and saved.")

# ====================== Lifecycle ======================
@bot.event
async def on_ready():
    logger.info(f"Logged in as {bot.user} (ID: {bot.user.id})")
    try:
        await bot.tree.sync()
        if GUILD_ID:
            guild = discord.Object(id=GUILD_ID)
            bot.tree.copy_global_to(guild=guild)
            await bot.tree.sync(guild=guild)
            logger.info(f"Commands synced to guild ID: {GUILD_ID}")
    except Exception as e:
        logger.error(f"Failed to sync commands: {e}")
    if not monitor_loop.is_running():
        monitor_loop.start()

def main():
    logger.info("Starting BSC Transaction Monitor (RPC receipts)")
    load_state()
    bot.run(DISCORD_TOKEN)

if __name__ == "__main__":
    main()
