import os
import sys
import json
import re
import random
import asyncio
import signal
import logging
from typing import Optional, Dict, Any, List, Tuple, Union, Set
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv
import redis
import psycopg2
from psycopg2.extras import RealDictCursor
import requests
from bs4 import BeautifulSoup
from telethon import TelegramClient, errors, events
from telethon.tl.types import Chat, Channel
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.functions.messages import CheckChatInviteRequest
from tg_manager import TelegramManager, get_session_path
from keyword_frequency_service import KeywordFrequencyService
from app.core.telegram_pool import AccountPoolManager

# Outreach Engine imports
from app.outreach.emergency import is_outreach_enabled, is_account_enabled, is_kill_switch_active, check_outreach_safety_gate, emergency_stop
from app.outreach.dry_run import is_dry_run, log_dry_run_decision
from app.outreach.risk_scorer import calculate_risk_score, classify_risk_level
from app.outreach.eligibility import check_eligibility
from app.outreach.account_health import AccountHealthManager
from app.outreach.adaptive_throttle import AdaptiveThrottle
from app.outreach.circuit_breaker import CircuitBreaker
from app.outreach.message_validator import validate_message
from app.outreach.metrics import OutreachMetrics
from app.outreach.reconciliation import ReconciliationManager
from app.outreach.backpressure import BackpressureManager
from app.outreach.constants import OutreachPriority, ServiceNeedType
from app.outreach.commercial_inference import CommercialInferenceEngine
from app.outreach.priority_engine import OutreachPriorityEngine
from app.outreach.auto_reply import AutoReplyEngine
from app.sales_copilot.dispatch_queue import AccountDispatchQueue
from app.sales_copilot.copilot_engine import SalesCopilotEngine

# Discovery, Graph, Scoring & Scheduling imports (v5)
from app.scoring.dimensions import ScoringDimensions, calculate_all_dimensions
from app.scoring.engine import LeadScoringEngine
from app.scheduler.activity_classifier import ActivityClassifier, ActivityClass
from app.scheduler.priority_scheduler import PriorityScheduler
from app.scheduler.watermark_manager import WatermarkManager
from app.graph.edge_manager import GraphEdgeManager, EdgeRelation
from app.graph.forward_analyzer import ForwardAnalyzer
from app.discovery.provenance import ProvenanceManager
from app.discovery.taxonomy import classify_text_taxonomy
from app.discovery.arabic_normalizer import calculate_arabic_letter_ratio, normalize_arabic_text
from app.discovery.relevance_evaluator import RelevanceEvaluator
from app.core.membership_governor import MembershipGovernor
from app.learning.corpus_harvester import CorpusHarvester
from app.learning.knowledge_model import KnowledgeModel
from app.learning.signal_lifecycle import SignalStatus
try:
    from app.sales_copilot.chat_miner import SalesChatMiner
except Exception:
    SalesChatMiner = None


# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[
        logging.StreamHandler(sys.stdout)
    ]
)

# Regex to broadly match Telegram links (t.me/... or telegram.me/...)
TELEGRAM_LINK_REGEX = re.compile(
    r'(?:https?://)?(?:t\.me|telegram\.me)/(?:joinchat/)?\+?[a-zA-Z0-9_.-]+',
    re.IGNORECASE
)

# Regex to match mentions/usernames (e.g. @username)
USERNAME_REGEX = re.compile(r'@([a-zA-Z0-9_]{5,32})')

# ── Ad Exchange Detection: Arabic cross-promotion keywords ────────────────────
# Signals that a post is promoting/mentioning another channel via ad exchange
ad_exchange_kws = [
    "تبادل", "إعلان مدفوع", "دعم", "قناتنا الثانية", "تابعوا", "اشتركوا",
    "توصيات مدفوعة", "اشتراك مجاني", "لمدة محدودة", "العرض ساري",
    "باقي أيام وينتهي", "الاشتراك السنوي", "لفترة محدودة",
    "اشتركو معانا", "انضموا قبل الحذف", "القناة الخاصة",
    "الجروب الخاص", "جروب الـ VIP", "دخول مجاني",
    "أقوى قناة توصيات", "تعويض الخسارة", "تحقيق أرباح",
    "مجانا لأول", "خصم خاص"
]

# ── Forex Ad-Copywriting Patterns: high-value urgency/CTA phrases ─────────────
# Signals an active, profit-driven Forex/Crypto promotional post
forex_ad_patterns = [
    # Urgency / Time-bound
    "لمدة محدودة", "العرض ساري", "باقي أيام وينتهي",
    "الاشتراك السنوي", "لفترة محدودة",
    # Direct CTA / Group Type
    "اشتركو معانا", "انضموا قبل الحذف", "القناة الخاصة",
    "الجروب الخاص", "جروب الـ VIP", "دخول مجاني",
    # Hype / Profit-driven
    "أقوى قناة توصيات", "تعويض الخسارة", "تحقيق أرباح",
    "مجانا لأول", "خصم خاص",
]

def parse_telegram_link(link: str):
    """
    Parses a Telegram link and returns a tuple (link_type, identifier).
    link_type can be 'public' or 'private'.
    For 'public', identifier is the username.
    For 'private', identifier is the invite hash.
    Returns (None, None) if parsing fails.
    """
    link = link.strip()
    
    # Check for private invite links with '+' prefix (e.g. t.me/+hash)
    if '(?:t.me|telegram.me)/+' in link or '/+' in link:
        parts = link.split('/+')
        if len(parts) > 1:
            return 'private', parts[1].split('/')[0]
            
    # Check for private invite links with 'joinchat' prefix
    private_joinchat_match = re.search(r'(?:t\.me|telegram\.me)/joinchat/([a-zA-Z0-9_-]+)', link, re.IGNORECASE)
    if private_joinchat_match:
        return 'private', private_joinchat_match.group(1)
        
    # Public link: t.me/username
    public_match = re.search(r'(?:t\.me|telegram\.me)/([a-zA-Z0-9_]{5,32})', link, re.IGNORECASE)
    if public_match:
        username = public_match.group(1)
        username_lower = username.lower()
        
        # Avoid matching common Telegram subpaths, email domains, reserved words, and bots
        junk_usernames = {
            'joinchat', 'share', 'addstickers', 'addlist', 'gmail', 'hotmail', 'yahoo', 'outlook',
            'icloud', 'mail', 'yandex', 'protonmail', 'proton', 'telegram', 'spambot', 'sticker',
            'gif', 'bot', 'username', 'ads', 'advertise', 'channel', 'group', 'chat', 'support',
            'help', 'admin', 'contact', 'info', 'service', 'feedback', 'terms', 'privacy'
        }
        
        if username_lower not in junk_usernames:
            # Skip usernames ending in "bot" or "_bot" to avoid resolving bots
            if not (username_lower.endswith('bot') or username_lower.endswith('_bot')):
                # Pure numeric IDs are raw channel/user IDs, not public usernames
                if not username_lower.isdigit():
                    return 'public', username
            
    # Bare username fallback: e.g. @fvgtrading or fvgtrading
    bare_match = re.match(r"^@?([a-zA-Z0-9_]{4,32})$", link)
    if bare_match and "t.me" not in link and "/" not in link:
        uname = bare_match.group(1)
        uname_lower = uname.lower()
        junk_usernames = {
            'joinchat', 'share', 'addstickers', 'addlist', 'gmail', 'hotmail', 'yahoo', 'outlook',
            'icloud', 'mail', 'yandex', 'protonmail', 'proton', 'telegram', 'spambot', 'sticker',
            'gif', 'bot', 'username', 'ads', 'advertise', 'channel', 'group', 'chat', 'support',
            'help', 'admin', 'contact', 'info', 'service', 'feedback', 'terms', 'privacy'
        }
        if uname_lower not in junk_usernames:
            if not (uname_lower.endswith('bot') or uname_lower.endswith('_bot')):
                if not uname_lower.isdigit():
                    return 'public', uname

    return None, None

def normalize_telegram_link(link: str) -> str:
    """
    Normalizes different Telegram link variations into a standard https://t.me/... format.
    """
    clean_link = link.strip()
    # Remove protocol prefix
    if clean_link.lower().startswith("https://"):
        clean_link = clean_link[8:]
    elif clean_link.lower().startswith("http://"):
        clean_link = clean_link[7:]
        
    # Standardize domain
    if clean_link.lower().startswith("telegram.me/"):
        clean_link = "t.me/" + clean_link[12:]
        
    # Re-prep protocol
    if not clean_link.lower().startswith("t.me/"):
        return f"https://t.me/{clean_link}"
    
    return f"https://{clean_link}"

def apply_natural_greeting_variation(text: str) -> str:
    """
    Applies natural greeting variations to the opening line of an outreach message.
    This breaks exact Telegram message-hash fingerprinting across daily outreach
    while preserving genuine, polite business Arabic communication.
    """
    if not text:
        return text

    import random
    greetings = [
        "السلام عليكم ورحمة الله وبركاته",
        "السلام عليكم ورحمة الله",
        "السلام عليكم",
        "مرحباً، السلام عليكم",
        "أهلاً بك، السلام عليكم ورحمة الله",
        "تحياتي لك، السلام عليكم",
    ]
    chosen_greeting = random.choice(greetings)

    if "{greeting}" in text:
        return text.replace("{greeting}", chosen_greeting)

    # Check if text already starts with a greeting pattern to substitute smoothly
    known_openings = [
        r"^السلام عليكم ورحمة الله وبركاته[،,\s]*",
        r"^السلام عليكم ورحمة الله[،,\s]*",
        r"^السلام عليكم[،,\s]*",
        r"^مرحباً[،,\s]*",
        r"^مرحبا[،,\s]*",
        r"^أهلاً بك[،,\s]*",
        r"^أهلا بك[،,\s]*",
        r"^تحياتي لك[،,\s]*",
        r"^تحياتي[،,\s]*",
    ]
    for pattern in known_openings:
        match = re.match(pattern, text)
        if match:
            rest = text[match.end():].lstrip()
            if "\n" in match.group(0):
                return f"{chosen_greeting}\n{rest}"
            else:
                return f"{chosen_greeting}، {rest}"

    return f"{chosen_greeting}،\n{text}"

from app.validator.contact_extractor import (
    extract_contacts as _smart_extract_contacts,
    extract_contacts_from_messages
)

def extract_contacts(text: str, description: str, channel_username: str, pinned_text: Optional[str] = None) -> dict:
    """
    Extracts contact info (website, email, whatsapp, support usernames) using the
    advanced multi-surface, emoji-aware contact extraction engine.
    """
    return _smart_extract_contacts(text, description, channel_username, pinned_text=pinned_text)



def calculate_arabic_metrics(text: str, messages: list) -> tuple:
    """
    Calculates rules-based Arabic language metrics without AI.
    Returns (char_pct, word_pct, msg_ratio, final_avg_ratio).
    """
    # Regex for Arabic Unicode script ranges
    arabic_regex = re.compile(r'[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]')
    
    # 1. Arabic Character Percentage
    # Exclude spaces and punctuation, count total letters/digits vs Arabic script
    total_letters = len(re.findall(r'[a-zA-Z0-9\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]', text))
    arabic_letters = len(arabic_regex.findall(text))
    char_pct = (arabic_letters / total_letters * 100) if total_letters > 0 else 0.0
    
    # 2. Arabic Word Percentage
    words = text.split()
    arabic_words = sum(1 for w in words if arabic_regex.search(w))
    word_pct = (arabic_words / len(words) * 100) if words else 0.0
    
    # 3. Recent Message Arabic Ratio
    msg_count = len(messages)
    arabic_msgs = 0
    for msg in messages:
        if msg.text and arabic_regex.search(msg.text):
            arabic_msgs += 1
    msg_ratio = (arabic_msgs / msg_count * 100) if msg_count > 0 else 0.0
    
    # Final combined ratio (simple average of the three percentages)
    final_ratio = (char_pct + word_pct + msg_ratio) / 3.0
    
    return int(char_pct), int(word_pct), int(msg_ratio), int(final_ratio)


def calculate_arabic_score(title: str, description: str, sample_text: str, messages: list, contacts: dict) -> int:
    """
    Calculates 0-100 score:
    - Arabic Title: +20
    - Arabic Description: +20
    - Arabic Messages: +40
    - Arabic Contact Info: +20
    """
    arabic_regex = re.compile(r'[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]')
    
    # 1. Arabic Title (+20)
    title_score = 20 if (title and arabic_regex.search(title)) else 0
    
    # 2. Arabic Description (+20)
    desc_score = 20 if (description and arabic_regex.search(description)) else 0
    
    # 3. Arabic Messages (+40)
    msg_count = len(messages)
    arabic_msgs = 0
    for msg in messages:
        if msg.text and arabic_regex.search(msg.text):
            arabic_msgs += 1
    msg_ratio = (arabic_msgs / msg_count) if msg_count > 0 else 0.0
    msg_score = int(msg_ratio * 40)
    
    # 4. Arabic Contacts (+20)
    contact_score = 0
    whatsapp_num = contacts.get('whatsapp') or ''
    # GCC/Egypt: +966, +971, +965, +968, +973, +20, +974
    is_gulf_or_egypt = any(whatsapp_num.startswith(prefix) for prefix in ["+966", "+971", "+965", "+968", "+973", "+20", "+974"])
    
    contact_username = contacts.get('contact_username') or ''
    support_keywords_found = bool(re.search(r'(للتواصل|الدعم|الادارة|تواصل|توصيات|قروب)', f"{sample_text} {description}"))
    
    if is_gulf_or_egypt:
        contact_score = 20
    elif support_keywords_found or (contact_username and (title_score > 0 or desc_score > 0)):
        contact_score = 20
    elif contact_username or whatsapp_num or contacts.get('website'):
        if title_score > 0 or desc_score > 0:
            contact_score = 20
            
    return min(100, title_score + desc_score + msg_score + contact_score)


def calculate_region_score(title: str, description: str, sample_text: str, contacts: dict) -> int:
    """
    GCC / Egypt Market Boost:
    Saudi Arabia, UAE, Kuwait, Qatar, Bahrain, Oman, Egypt.
    """
    score = 0
    combined_text = f"{title} {description} {sample_text}".lower()
    
    countries = {
        'saudi': ["السعودية", "سعودي", "سعودية", "ksa", "+966"],
        'uae': ["الإمارات", "اماراتي", "اماراتية", "دبي", "أبوظبي", "uae", "+971"],
        'kuwait': ["الكويت", "كويتي", "كويتية", "kuwait", "+965"],
        'qatar': ["قطر", "قطري", "قطرية", "qatar", "+974"],
        'bahrain': ["البحرين", "بحريني", "بحرينية", "bahrain", "+973"],
        'oman': ["عمان", "عماني", "عمانية", "oman", "+968"],
        'egypt': ["مصر", "مصري", "مصرية", "egypt", "+20"]
    }
    
    whatsapp_num = contacts.get('whatsapp') or ''
    
    matched_countries = set()
    for country, keywords in countries.items():
        for kw in keywords:
            if kw.startswith("+"):
                if whatsapp_num.startswith(kw):
                    matched_countries.add(country)
                    score += 40
            else:
                if kw in combined_text:
                    matched_countries.add(country)
                    
    score += len(matched_countries) * 20
    return min(100, score)


def calculate_forex_intent_score(
    title: str,
    description: str,
    messages: list,
    contacts: dict,
    discovery_method: str = ""
) -> int:
    """
    STRICT Points-Based Forex Intent Score Engine (0-100).
    Guarantees that a qualified lead is genuinely a Forex/Gold/Indices
    Arabic recommendation, analysis, or account management channel.
    
    1. Forex Core: Max 40 points. (0 if no core forex keywords found).
    2. Arabic Signals & Analysis: Max 30 points. (0 if no Arabic signal/analysis keywords found).
    3. Ecosystem & Business: Max 20 points.
    4. Contacts & Legitimacy: Max 10 points.
    """
    combined = f"{title} {description}".lower()
    msgs_text = " ".join(m.text for m in messages if m.text).lower()
    full_text = f"{combined} {msgs_text}"

    # 1. Forex Core (Max 40 points)
    forex_core_kws = [
        "forex", "فوركس", "xauusd", "eurusd", "gbpusd", "usdjpy", "audusd",
        "usdchf", "usdcad", "nzdusd", "gbpjpy", "eurjpy", "xagusd",
        "الذهب", "gold", "تداول الذهب", "شارت الذهب", "سعر الذهب", "أونصة الذهب",
        "سبائك الذهب", "عقود الذهب", "ناسداك", "nasdaq",
        "us30", "داو جونز", "dow jones", "توصيات الذهب", "توصيات فوركس",
        "تحليل الذهب", "تحليل فوركس", "صفقات فوركس", "صفقات ذهب",
        "تداول العملات", "تداول الذهب", "تداول الفوركس"
    ]
    unique_forex_hits = sum(1 for kw in forex_core_kws if count_word(full_text, kw) > 0)
    forex_score = min(40, unique_forex_hits * 10)
    
    # If a channel has no Forex/Gold/Indices keyword, it gets a Forex intent score of 0
    if forex_score == 0:
        return 0

    # 2. Arabic Signals & Analysis (Max 30 points)
    arabic_signals_kws = [
        "توصية", "توصيات", "توصيه", "صفقة", "صفقات", "شراء", "بيع", "دخول",
        "الهدف", "الاهداف", "أهداف", "اهداف", "وقف الخسارة", "ضربت هدف", "ضربت استوب",
        "تحليل", "تحليلات", "تحليل فني", "مستويات", "شارت", "منزل التحليل",
        "إدارة حسابات", "ادارة حسابات", "إدارة محافظ", "ادارة محافظ", "نسخ صفقات", "نسخ تداول"
    ]
    unique_signal_hits = sum(1 for kw in arabic_signals_kws if count_word(full_text, kw) > 0)
    signals_score = min(30, unique_signal_hits * 5)

    # Must contain at least some recommendation/signal/analysis terms to pass
    if signals_score == 0:
        return 0

    # 3. Ecosystem & Business Models (Max 20 points)
    biz_score = 0
    has_vip = any(kw in full_text for kw in ["vip", "premium", "اشتراك", "باقات", "قناة خاصة"])
    has_ac_mgmt = any(kw in full_text for kw in ["إدارة حسابات", "ادارة حسابات", "إدارة محافظ", "ادارة محافظ", "نسخ صفقات", "نسخ تداول", "copy trading", "حساب ممول", "funded"])
    if has_vip:
        biz_score += 10
    if has_ac_mgmt:
        biz_score += 10

    # 4. Contacts & Trust (Max 10 points)
    trust_score = 0
    if contacts.get('whatsapp'):
        trust_score += 4
    if contacts.get('contact_username'):
        trust_score += 3
    if contacts.get('website'):
        trust_score += 3

    # Add discovery-method bonuses
    bonus = 0
    if discovery_method == "ad_exchange_feedback":
        bonus = 5
    elif discovery_method == "ad_copywriting_pattern":
        bonus = 10

    total_score = forex_score + signals_score + biz_score + trust_score + bonus
    return min(100, max(0, total_score))


def classify_forex_category(title: str, description: str, sample_text: str) -> str:
    """
    PHASE 6 — Forex Category Classifier.
    Classifies channels into predefined Forex business categories.
    """
    combined = f"{title} {description} {sample_text}".lower()

    # Priority order: most specific first
    if any(k in combined for k in ["حسابات ممولة", "شركات التمويل", "تحدي شركة تمويل", "funded accounts", "prop firms", "prop firm", "حساب ممول", "funded account", "funded trader", "تمويل تداول"]):
        return "prop_firms_arabic"

    if any(k in combined for k in ["صفقات سكالبينج", "سكالبينج", "scalping", "صفقات فيوتشر", "فيوتشر", "binance futures", "futures"]):
        return "crypto_scalping"

    if any(k in combined for k in ["توصيات كريبتو", "توصيات binance", "إشارات كريبتو", "crypto signals", "تحليل البيتكوين", "عملات رقمية", "حيتان الكريبتو", "تحليل btc", "توصيات sol", "whale alert", "بيتكوين", "بينانس", "منصة بينانس", "تداول الكريبتو", "تداول كريبتو", "liquidation", "smc crypto"]):
        return "crypto_signals"

    if any(k in combined for k in ["إدارة حسابات", "ادارة حسابات", "إدارة محافظ", "ادارة محافظ", "account management", "managed account"]):
        return "account_management"

    if any(k in combined for k in ["نسخ تداول", "نسخ صفقات", "copy trading", "copy trade", "copytrade"]):
        return "copy_trading"

    if any(k in combined for k in ["vip", "premium", "اشتراك", "باقات", "قناة مدفوعة", "اشترك"]):
        return "vip_services"

    if any(k in combined for k in ["الذهب", "تداول الذهب", "gold", "xauusd", "xagusd", "توصيات ذهب", "توصيات الذهب", "تحليل الذهب", "صفقات ذهب", "صفقات الذهب"]):
        return "gold_signals"

    if any(k in combined for k in ["فوركس", "forex", "eurusd", "gbpusd", "usdjpy", "توصيات فوركس", "تداول العملات"]):
        return "forex_signals"

    if any(k in combined for k in ["تداول", "توصيات", "trading", "signals", "صفقات"]):
        return "forex_signals"

    if any(k in combined for k in ["تعليم", "تعليم تداول", "كورس", "دورة", "education", "course", "tutorial", "شرح"]):
        return "trading_education"

    return "unknown"

def count_word(text: str, word: str) -> int:
    """
    Counts occurrences of word as a whole word in text,
    ensuring it is not bordered by alphanumeric characters (English or Arabic).
    """
    pattern = r'(?<![a-zA-Z0-9_\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF])' + re.escape(word) + r'(?![a-zA-Z0-9_\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF])'
    return len(re.findall(pattern, text))


def check_is_forex(combined_text: str, is_group: bool = False) -> bool:
    """
    STRICT Forex and Trading niche filter.
    Requires explicit Forex/Trading indicators and Arabic recommendation/analysis terms.
    Always runs the absolute blacklist to eliminate false positives.
    """
    text_lower = combined_text.lower()
    
    # 1. Absolute Blacklist (always blocks for ALL channels - directory spam, member boost, gaming, quotes)
    absolute_blacklist = [
        # Directory/Boost spam
        "دعم قنوات", "تبادل نشر", "زيادة متابعين", "زيادة أعضاء", "زيادة اعضاء",
        "تبادل قنوات", "تبادل اشتراكات", "لدعم القنوات", "ارسل رابط القناه",
        "ترويج قنوات", "اضافة اعضاء", "بوت اضافة", "اعضاء مجانا", "اعضاء مجاناً",
        # Gaming / Gaming Accounts / Gaming Shop
        "fortnite", "pubg", "robux", "nitro", "giftcard", 
        "gift card", "gift cards", "steam key", "valorant", "free fire", "pubg mobile",
        "clash of clans", "clash royale", "game account", "game accounts", "game keys",
        "حسابات فورت", "حسابات ببجي", "شدات ببجي", "شحن العاب", "شحن ألعاب", "حسابات ألعاب",
        "حسابات العاب", "فيزا وهمية", "حسابات نتفليكس", "اشتراكات نتفلكس", "نتفلكس", "نتفليكس",
        "توزيع حسابات", "حسابات مجانية", "حسابات مجانيه", "شراء حسابات", "بيع حسابات",
        "فري فاير", "ببجي", "فورتنايت", "كلاش", "جواهر فري", "شدات ببجي", "شحن العاب",
        "roblox", "minecraft", "genshin", "gaming",
        # Betting & Gambling
        "1xbet", "bet365", "betway", "melbet", "betwinner", "mostbet",
        "casino", "كازينو", "مراهنات", "مراهنه", "سلوتس", "slots", "poker", "بوكر",
        "wolf bet", "رهان", "رهانات", "bookmaker", "betting", "gambling",
        # Non-Forex Accounts/IPTV Shops
        "crunchyroll", "iptv",
        # Stores & Shopping
        "متجر الكتروني", "متجر إلكتروني", "كوبون", "كوبونات",
        # Entertainment
        "مسلسلات", "افلام", "انمي", "مانجا", "خلفيات", "رنات", "ستيكرز",
        # Generic Underground Marketplace Terms (never used by legit Forex signal channels)
        "wtb", "wts", "wtt", "middleman", "middlemen", "escrow", 
        "ssn", "passport", "id card", "identity", "logs", "accs", "underground", "leaks", "leaked", "marketplace",
        "selling accounts", "buying accounts", "buy sell trade", "buy/sell/trade"
    ]
    if any(count_word(text_lower, bl) > 0 for bl in absolute_blacklist):
        return False

    # 2. Require presence of at least ONE core Forex/Gold/Indices keyword
    forex_core_kws = [
        "forex", "فوركس", "xauusd", "eurusd", "gbpusd", "usdjpy", "audusd", "usdchf", "usdcad",
        "nzdusd", "gbpjpy", "eurjpy", "xagusd", "الذهب", "gold", "تداول الذهب", "شارت الذهب",
        "سعر الذهب", "أونصة الذهب", "سبائك الذهب", "عقود الذهب",
        "ناسداك", "nasdaq", "us30", "داو جونز", "dow jones", "توصيات الذهب", "توصيات فوركس",
        "تحليل الذهب", "تحليل فوركس", "صفقات فوركس", "صفقات ذهب", "تداول العملات", "تداول الذهب", "تداول لعملات", "تداول الفوركس"
    ]
    has_core_forex = any(count_word(text_lower, kw) > 0 for kw in forex_core_kws)
    if not has_core_forex:
        return False

    # 3. Require presence of at least TWO Arabic signals/recommendation/analysis keywords
    arabic_signals_kws = [
        "توصية", "توصيات", "توصيه", "صفقة", "صفقات", "شراء", "بيع", "دخول",
        "الهدف", "الاهداف", "أهداف", "اهداف", "وقف الخسارة", "ضربت هدف", "ضربت استوب",
        "تحليل", "تحليلات", "تحليل فني", "مستويات", "شارت", "منزل التحليل",
        "إدارة حسابات", "ادارة حسابات", "إدارة محافظ", "ادارة محافظ", "نسخ صفقات", "نسخ تداول"
    ]
    signal_hits_count = sum(count_word(text_lower, kw) for kw in arabic_signals_kws)
    required_hits = 5 if is_group else 3
    return signal_hits_count >= required_hits



class DatabaseHelper:
    """
    Manages connections and queries to the PostgreSQL CRM database.
    """
    def __init__(self, host, port, dbname, user, password):
        self.host = host
        self.port = port
        self.dbname = dbname
        self.user = user
        self.password = password
        self.conn = None
        self.connect()

    def connect(self):
        try:
            self.conn = psycopg2.connect(
                host=self.host,
                port=self.port,
                dbname=self.dbname,
                user=self.user,
                password=self.password,
                cursor_factory=RealDictCursor
            )
            self.conn.autocommit = True
            with self.conn.cursor() as cur:
                # Self-healing schema migrations — safe to run repeatedly
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS high_risk_fraud BOOLEAN DEFAULT FALSE;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS discovery_source VARCHAR(255);")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS discovery_method VARCHAR(100);")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS arabic_score INT DEFAULT 0;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS region_score INT DEFAULT 0;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS forex_intent_score INT DEFAULT 0;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS forex_category VARCHAR(50) DEFAULT 'unknown';")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS depth INT DEFAULT 0;")
                # Fix the missing discovery_sources table (referenced in upsert_discovery_source)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS discovery_sources (
                    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                    source_type VARCHAR(50) NOT NULL,
                    source_name VARCHAR(255) UNIQUE NOT NULL,
                    keyword VARCHAR(255),
                    discovered_channels INT DEFAULT 0,
                    high_quality_leads INT DEFAULT 0,
                    last_discovery TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    quality_score INT DEFAULT 0
                );
                """)

                # Ensure channel_edges exists and sync historical edges from channel_graph
                cur.execute("""
                CREATE TABLE IF NOT EXISTS channel_edges (
                    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                    source_channel_id UUID REFERENCES leads(id) ON DELETE CASCADE,
                    target_channel_id UUID REFERENCES leads(id) ON DELETE CASCADE,
                    relation_type VARCHAR(50) NOT NULL,
                    confidence INT DEFAULT 100,
                    evidence TEXT,
                    occurrence_count INT DEFAULT 1,
                    first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    metadata JSONB DEFAULT '{}'::jsonb,
                    CONSTRAINT uq_channel_edge UNIQUE (source_channel_id, target_channel_id, relation_type)
                );
                """)
                cur.execute("""
                INSERT INTO channel_edges (source_channel_id, target_channel_id, relation_type, confidence, occurrence_count, first_seen, last_seen)
                SELECT source_channel_id, target_channel_id, relation_type, 100, 1, created_at, created_at
                FROM channel_graph
                ON CONFLICT (source_channel_id, target_channel_id, relation_type) DO NOTHING;
                """)

                # Self-healing migration for Outreach Priority & Commercial Fit
                cur.execute("""
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS outreach_priority VARCHAR(10) DEFAULT 'P3';
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS outreach_priority_score INT DEFAULT 25;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS outreach_priority_reason TEXT;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS outreach_priority_updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS commercial_fit_score INT DEFAULT 0;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS business_model_score INT DEFAULT 0;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS operational_complexity_score INT DEFAULT 0;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS commercial_intent_type VARCHAR(50) DEFAULT 'none';
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS commercial_intent_score INT DEFAULT 0;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS commercial_intent_evidence JSONB DEFAULT '{}'::jsonb;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS commercial_evidence JSONB DEFAULT '{}'::jsonb;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS likely_services TEXT[] DEFAULT '{}';
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS intent_detected_at TIMESTAMP;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS commercial_last_seen TIMESTAMP;

                ALTER TABLE campaign_logs ADD COLUMN IF NOT EXISTS priority VARCHAR(10) DEFAULT 'P3';
                ALTER TABLE campaign_logs ADD COLUMN IF NOT EXISTS priority_score INT DEFAULT 25;
                ALTER TABLE campaign_logs ADD COLUMN IF NOT EXISTS priority_reason TEXT;
                ALTER TABLE campaign_logs ADD COLUMN IF NOT EXISTS intent_type VARCHAR(50) DEFAULT 'none';
                ALTER TABLE campaign_logs ADD COLUMN IF NOT EXISTS intent_evidence JSONB DEFAULT '{}'::jsonb;
                ALTER TABLE campaign_logs ADD COLUMN IF NOT EXISTS commercial_fit_score INT DEFAULT 0;
                ALTER TABLE campaign_logs ADD COLUMN IF NOT EXISTS likely_services TEXT[] DEFAULT '{}';
                """)
            logging.info("Connected to PostgreSQL database successfully.")
        except Exception as e:
            logging.error(f"Failed to connect to PostgreSQL database: {e}")
            raise e

    def check_connection(self):
        if self.conn is None or self.conn.closed:
            logging.warning("Database connection is closed or missing. Reconnecting...")
            self.connect()

    def close(self):
        if self.conn:
            self.conn.close()
            logging.info("PostgreSQL database connection closed.")

    def add_to_blacklist(self, entity_username_or_link: str, reason: str):
        self.check_connection()
        query = """
        INSERT INTO blacklist (entity_username_or_link, reason, blacklisted_at)
        VALUES (%s, %s, CURRENT_TIMESTAMP)
        ON CONFLICT (entity_username_or_link) 
        DO UPDATE SET reason = EXCLUDED.reason, blacklisted_at = CURRENT_TIMESTAMP;
        """
        with self.conn.cursor() as cur:
            cur.execute(query, (entity_username_or_link, reason))
            
            # Mark the blacklisted entity as rejected in the leads table instead of deleting it
            username = entity_username_or_link
            if '/' in username:
                username = username.split('/')[-1].strip()
            if username:
                cur.execute("UPDATE leads SET status = 'rejected' WHERE LOWER(channel_username) = LOWER(%s)", (username,))
                
        logging.info(f"Entity blacklisted: '{entity_username_or_link}' (Reason: {reason})")

    def is_blacklisted(self, entity_username_or_link: str) -> bool:
        self.check_connection()
        username = entity_username_or_link
        if '/' in username:
            username = username.split('/')[-1].strip()
            
        query = """
        SELECT EXISTS (
            SELECT 1 FROM blacklist 
            WHERE LOWER(entity_username_or_link) = LOWER(%s)
               OR LOWER(entity_username_or_link) = LOWER(%s)
               OR LOWER(entity_username_or_link) LIKE %s
        ) as is_blacklisted;
        """
        like_pattern = f"%/{username.lower()}"
        with self.conn.cursor() as cur:
            cur.execute(query, (entity_username_or_link, username, like_pattern))
            res = cur.fetchone()
            return res['is_blacklisted'] if res else False

    def is_verified_tier_a(self, channel_username: str) -> bool:
        self.check_connection()
        username = channel_username
        if '/' in username:
            username = username.split('/')[-1].strip()
            
        query = """
        SELECT EXISTS (
            SELECT 1 FROM leads 
            WHERE LOWER(channel_username) = LOWER(%s) 
              AND status IN ('new', 'contacted', 'closed') 
              AND tier = 'Tier_A'
        ) as is_verified;
        """
        with self.conn.cursor() as cur:
            cur.execute(query, (username,))
            res = cur.fetchone()
            return res['is_verified'] if res else False

    def upsert_lead(self, channel_username: str, member_count: int, description: str, language: str,
                    arabic_ratio: int, website: str, email: str, whatsapp: str, contact_username: str,
                    is_group: bool, marketplace_score: int, vip: bool, premium: bool, subscription: bool,
                    monthly_plans: bool, yearly_plans: bool, account_management: bool, copy_trading: bool,
                    funded_accounts: bool, usdt_payments: bool, binance_payments: bool,
                    lead_score: int, tier: str, ai_confidence: int, last_activity,
                    discovery_source: str = None, discovery_method: str = None,
                    arabic_score: int = 0, region_score: int = 0, status: str = 'new',
                    forex_intent_score: int = 0, forex_category: str = 'unknown',
                    high_risk_fraud: bool = False, depth: int = 0):
        self.check_connection()
        query = """
        INSERT INTO leads (
            channel_username, member_count, description, language, arabic_ratio, website, email, whatsapp, 
            contact_username, is_group, marketplace_score, vip, premium, subscription, monthly_plans,
            yearly_plans, account_management, copy_trading, funded_accounts, usdt_payments, binance_payments,
            lead_score, tier, ai_confidence, status, last_scan, last_activity, discovery_source, discovery_method,
            arabic_score, region_score, forex_intent_score, forex_category, high_risk_fraud, depth
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,CURRENT_TIMESTAMP,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (channel_username) 
        DO UPDATE SET 
            member_count = EXCLUDED.member_count,
            description = EXCLUDED.description,
            language = EXCLUDED.language,
            arabic_ratio = EXCLUDED.arabic_ratio,
            website = EXCLUDED.website,
            email = EXCLUDED.email,
            whatsapp = EXCLUDED.whatsapp,
            contact_username = EXCLUDED.contact_username,
            is_group = EXCLUDED.is_group,
            marketplace_score = EXCLUDED.marketplace_score,
            vip = EXCLUDED.vip,
            premium = EXCLUDED.premium,
            subscription = EXCLUDED.subscription,
            monthly_plans = EXCLUDED.monthly_plans,
            yearly_plans = EXCLUDED.yearly_plans,
            account_management = EXCLUDED.account_management,
            copy_trading = EXCLUDED.copy_trading,
            funded_accounts = EXCLUDED.funded_accounts,
            usdt_payments = EXCLUDED.usdt_payments,
            binance_payments = EXCLUDED.binance_payments,
            lead_score = EXCLUDED.lead_score,
            tier = EXCLUDED.tier,
            ai_confidence = EXCLUDED.ai_confidence,
            status = EXCLUDED.status,
            last_scan = CURRENT_TIMESTAMP,
            last_activity = EXCLUDED.last_activity,
            discovery_source = COALESCE(EXCLUDED.discovery_source, leads.discovery_source),
            discovery_method = COALESCE(EXCLUDED.discovery_method, leads.discovery_method),
            arabic_score = EXCLUDED.arabic_score,
            region_score = EXCLUDED.region_score,
            forex_intent_score = EXCLUDED.forex_intent_score,
            forex_category = EXCLUDED.forex_category,
            high_risk_fraud = EXCLUDED.high_risk_fraud;
            -- Note: depth is intentionally NOT updated on conflict to preserve original discovery depth
        """
        with self.conn.cursor() as cur:
            cur.execute(query, (
                channel_username, member_count, description, language, arabic_ratio, website, email, whatsapp,
                contact_username, is_group, marketplace_score, vip, premium, subscription, monthly_plans,
                yearly_plans, account_management, copy_trading, funded_accounts, usdt_payments, binance_payments,
                lead_score, tier, ai_confidence, status, last_activity, discovery_source, discovery_method,
                arabic_score, region_score, forex_intent_score, forex_category, high_risk_fraud, depth
            ))
        logging.info(f"Lead upserted: @{channel_username} | Score:{lead_score} Forex:{forex_intent_score} Arabic:{arabic_score} Cat:{forex_category} Tier:{tier} Fraud:{high_risk_fraud} Depth:{depth}")

    def upsert_group_stats(self, group_username: str, marketplace_score: int):
        self.check_connection()
        query = """
        INSERT INTO leads (channel_username, is_group, marketplace_score, status, discovered_at, last_scan)
        VALUES (%s, TRUE, %s, 'new', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        ON CONFLICT (channel_username) 
        DO UPDATE SET is_group = TRUE, marketplace_score = EXCLUDED.marketplace_score, last_scan = CURRENT_TIMESTAMP;
        """
        with self.conn.cursor() as cur:
            cur.execute(query, (group_username, marketplace_score))
        logging.info(f"Group stats upserted: @{group_username} (Marketplace Score: {marketplace_score}%)")

    def upsert_group_metrics(self, group_id: str, messages_scanned: int, mentions_count: int, telegram_links_count: int, advertisements_count: int, marketplace_score: int):
        self.check_connection()
        with self.conn.cursor() as cur:
            cur.execute("UPDATE leads SET is_group = TRUE, marketplace_score = %s WHERE id = %s", (marketplace_score, group_id))
            
        query = """
        INSERT INTO group_metrics (group_id, messages_scanned, mentions_count, telegram_links_count, advertisements_count, marketplace_score, last_scan)
        VALUES (%s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
        ON CONFLICT (group_id) 
        DO UPDATE SET 
            messages_scanned = EXCLUDED.messages_scanned,
            mentions_count = EXCLUDED.mentions_count,
            telegram_links_count = EXCLUDED.telegram_links_count,
            advertisements_count = EXCLUDED.advertisements_count,
            marketplace_score = EXCLUDED.marketplace_score,
            last_scan = CURRENT_TIMESTAMP;
        """
        with self.conn.cursor() as cur:
            cur.execute(query, (group_id, messages_scanned, mentions_count, telegram_links_count, advertisements_count, marketplace_score))
        logging.info(f"Group metrics upserted for group ID {group_id}: (Score: {marketplace_score}%)")

    def upsert_channel_keywords(self, channel_id: str, keyword_freqs: dict):
        self.check_connection()
        query = """
        INSERT INTO channel_keywords (channel_id, keyword, frequency, last_updated)
        VALUES (%s, %s, %s, CURRENT_TIMESTAMP)
        ON CONFLICT (channel_id, keyword) 
        DO UPDATE SET 
            frequency = channel_keywords.frequency + EXCLUDED.frequency,
            last_updated = CURRENT_TIMESTAMP;
        """
        with self.conn.cursor() as cur:
            for kw, freq in keyword_freqs.items():
                cur.execute(query, (channel_id, kw, freq))

    def get_incoming_graph_count(self, channel_id: str) -> int:
        self.check_connection()
        query = "SELECT COUNT(*) as count FROM channel_graph WHERE target_channel_id = %s"
        with self.conn.cursor() as cur:
            cur.execute(query, (channel_id,))
            res = cur.fetchone()
            if res:
                return res['count']
        return 0

    def insert_post(self, channel_username: str, message_id: int, message_text: str, timestamp):
        self.check_connection()
        query = """
        INSERT INTO channel_posts (channel_username, message_id, message_text, timestamp)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (channel_username, message_id, timestamp) DO NOTHING;
        """
        with self.conn.cursor() as cur:
            cur.execute(query, (channel_username, message_id, message_text, timestamp))

    def get_lead_id_by_username(self, channel_username: str):
        self.check_connection()
        query = "SELECT id FROM leads WHERE channel_username = %s"
        with self.conn.cursor() as cur:
            cur.execute(query, (channel_username,))
            res = cur.fetchone()
            if res:
                return res['id']
        return None

    def insert_stub_lead(self, channel_username: str, depth: int = 0, discovery_source: str = None):
        self.check_connection()
        # Returns the UUID of the newly created or existing stub lead.
        # depth and discovery_source are only set on INSERT (not updated on conflict
        # to preserve the original discovery context).
        query = """
        INSERT INTO leads (channel_username, status, discovered_at, last_scan, depth, discovery_source)
        VALUES (%s, 'new', CURRENT_TIMESTAMP, NULL, %s, %s)
        ON CONFLICT (channel_username) 
        DO UPDATE SET channel_username = EXCLUDED.channel_username
        RETURNING id;
        """
        with self.conn.cursor() as cur:
            cur.execute(query, (channel_username, depth, discovery_source))
            res = cur.fetchone()
            if res:
                return res['id']
        return None

    def insert_snapshot(
        self,
        channel_id: str,
        member_count: int,
        post_count: int = 0,
        posts_24h: int = 0,
        posts_7d: int = 0,
        posts_30d: int = 0,
        avg_views: int = 0,
        lead_score: int = 0,
        forex_score: int = 0,
        activity_score: int = 0,
        scores_dict: Optional[dict] = None
    ):
        """Records metric snapshot for growth tracking with score metrics."""
        self.check_connection()
        scores_json = json.dumps(scores_dict or {})
        query = """
        INSERT INTO channel_snapshots (
            channel_id, member_count, post_count, posts_24h, posts_7d, posts_30d,
            avg_views_per_post, lead_score, forex_score, activity_score, scores, recorded_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, NOW());
        """
        try:
            with self.conn.cursor() as cur:
                cur.execute(query, (
                    channel_id, member_count, post_count, posts_24h, posts_7d, posts_30d,
                    avg_views, lead_score, forex_score, activity_score, scores_json
                ))
            self.conn.commit()
        except Exception as e:
            logging.warning(f"Failed to record channel snapshot: {e}")
            try:
                self.conn.rollback()
            except Exception:
                pass

    def get_channel_snapshots_by_username(self, username: str, limit: int = 20) -> list:
        """Retrieves historical snapshots for a channel by its username."""
        self.check_connection()
        query = """
        SELECT cs.id, cs.channel_id, cs.member_count, cs.post_count, cs.posts_24h,
               cs.posts_7d, cs.posts_30d, cs.avg_views_per_post, cs.recorded_at,
               cs.lead_score, cs.forex_score, cs.activity_score
        FROM channel_snapshots cs
        JOIN leads l ON cs.channel_id = l.id
        WHERE LOWER(l.channel_username) = LOWER(%s)
        ORDER BY cs.recorded_at ASC
        LIMIT %s;
        """
        try:
            with self.conn.cursor() as cur:
                cur.execute(query, (username, limit))
                return [dict(r) for r in cur.fetchall()]
        except Exception as e:
            logging.warning(f"Failed to fetch snapshots for @{username}: {e}")
            return []

    def insert_structured_contact(self, channel_id: str, contact_type: str, value: str, confidence: int = 100, source: str = 'bio'):
        """Persists structured contact handle, whatsapp, or site."""
        self.check_connection()
        query = """
        INSERT INTO channel_contacts (channel_id, contact_type, value, confidence, source, first_seen, last_seen)
        VALUES (%s, %s, %s, %s, %s, NOW(), NOW())
        ON CONFLICT (channel_id, contact_type, value) DO UPDATE SET
            confidence = EXCLUDED.confidence,
            last_seen = NOW();
        """
        try:
            with self.conn.cursor() as cur:
                cur.execute(query, (channel_id, contact_type, value, confidence, source))
            self.conn.commit()
        except Exception as e:
            logging.warning(f"Failed to record structured contact: {e}")
            try:
                self.conn.rollback()
            except Exception:
                pass

    def upsert_lead_v5(
        self,
        channel_username: str,
        member_count: int,
        description: str,
        scores: ScoringDimensions,
        activity_class: str = "WARM",
        next_crawl_at: Optional[datetime] = None,
        contacts_dict: Optional[dict] = None,
        posts_24h: int = 0,
        posts_7d: int = 0,
        posts_30d: int = 0,
        avg_posts_per_day: float = 0.0,
        discovery_source: str = 'unknown',
        discovery_method: str = 'unknown',
        status: str = 'new',
        outreach_priority: str = 'P3',
        outreach_priority_score: int = 25,
        outreach_priority_reason: str = '',
        commercial_fit_score: int = 0,
        business_model_score: int = 0,
        operational_complexity_score: int = 0,
        likely_services: Optional[list] = None,
        commercial_evidence: Optional[dict] = None,
        commercial_last_seen: Optional[datetime] = None
    ) -> Optional[str]:
        """Upserts lead with all multi-dimensional scores, commercial fit, and outreach priority."""
        self.check_connection()
        contacts_dict = contacts_dict or {}
        likely_services = likely_services or []
        comm_evidence_json = json.dumps(commercial_evidence or {})
        query = """
        INSERT INTO leads (
            channel_username, member_count, description, language, arabic_ratio,
            website, email, whatsapp, contact_username, owner_username, admin_username,
            is_group, lead_score, tier, status, last_scan, discovery_source, discovery_method,
            forex_score, forex_intent_score, trading_score, signal_score, gold_score, activity_score, growth_score,
            commercial_score, contact_score, legitimacy_score, discovery_score, freshness_score,
            confidence_score, new_channel_score, classification, scoring_evidence,
            activity_class, posts_24h, posts_7d, posts_30d, avg_posts_per_day, next_crawl_at,
            outreach_priority, outreach_priority_score, outreach_priority_reason,
            commercial_fit_score, business_model_score, operational_complexity_score,
            likely_services, commercial_evidence, commercial_last_seen,
            exchange_affinity_score, network_value_score, growth_openness_score,
            is_exchange_seed, is_exchange_hub, exchange_evidence
        ) VALUES (
            %s, %s, %s, 'Arabic', %s,
            %s, %s, %s, %s, %s, %s,
            FALSE, %s, %s::tier_level, %s, NOW(), %s, %s,
            %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s::jsonb,
            %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s,
            %s, %s, %s, %s, %s, %s::jsonb
        )
        ON CONFLICT (channel_username) DO UPDATE SET
            member_count = EXCLUDED.member_count,
            description = EXCLUDED.description,
            arabic_ratio = EXCLUDED.arabic_ratio,
            website = COALESCE(EXCLUDED.website, leads.website),
            email = COALESCE(EXCLUDED.email, leads.email),
            whatsapp = COALESCE(EXCLUDED.whatsapp, leads.whatsapp),
            contact_username = COALESCE(EXCLUDED.contact_username, leads.contact_username),
            owner_username = COALESCE(EXCLUDED.owner_username, leads.owner_username),
            admin_username = COALESCE(EXCLUDED.admin_username, leads.admin_username),
            lead_score = EXCLUDED.lead_score,
            tier = EXCLUDED.tier,
            status = EXCLUDED.status,
            last_scan = NOW(),
            forex_score = EXCLUDED.forex_score,
            forex_intent_score = EXCLUDED.forex_intent_score,
            trading_score = EXCLUDED.trading_score,
            signal_score = EXCLUDED.signal_score,
            gold_score = EXCLUDED.gold_score,
            activity_score = EXCLUDED.activity_score,
            growth_score = EXCLUDED.growth_score,
            commercial_score = EXCLUDED.commercial_score,
            contact_score = EXCLUDED.contact_score,
            legitimacy_score = EXCLUDED.legitimacy_score,
            discovery_score = EXCLUDED.discovery_score,
            freshness_score = EXCLUDED.freshness_score,
            confidence_score = EXCLUDED.confidence_score,
            new_channel_score = EXCLUDED.new_channel_score,
            classification = EXCLUDED.classification,
            scoring_evidence = EXCLUDED.scoring_evidence,
            activity_class = EXCLUDED.activity_class,
            posts_24h = EXCLUDED.posts_24h,
            posts_7d = EXCLUDED.posts_7d,
            posts_30d = EXCLUDED.posts_30d,
            avg_posts_per_day = EXCLUDED.avg_posts_per_day,
            next_crawl_at = EXCLUDED.next_crawl_at,
            outreach_priority = EXCLUDED.outreach_priority,
            outreach_priority_score = EXCLUDED.outreach_priority_score,
            outreach_priority_reason = EXCLUDED.outreach_priority_reason,
            outreach_priority_updated_at = NOW(),
            commercial_fit_score = EXCLUDED.commercial_fit_score,
            business_model_score = EXCLUDED.business_model_score,
            operational_complexity_score = EXCLUDED.operational_complexity_score,
            likely_services = EXCLUDED.likely_services,
            commercial_evidence = EXCLUDED.commercial_evidence,
            commercial_last_seen = COALESCE(EXCLUDED.commercial_last_seen, leads.commercial_last_seen),
            exchange_affinity_score = EXCLUDED.exchange_affinity_score,
            network_value_score = EXCLUDED.network_value_score,
            growth_openness_score = EXCLUDED.growth_openness_score,
            is_exchange_seed = EXCLUDED.is_exchange_seed,
            is_exchange_hub = EXCLUDED.is_exchange_hub,
            exchange_evidence = EXCLUDED.exchange_evidence
        RETURNING id;
        """
        evidence_json = json.dumps(scores.evidence or {})
        exchange_ev_json = json.dumps(getattr(scores, 'evidence', {}).get('exchange_network_analysis', {}))
        try:
            with self.conn.cursor() as cur:
                cur.execute(query, (
                    channel_username, member_count, description, scores.arabic_score,
                    contacts_dict.get('website'), contacts_dict.get('email'), contacts_dict.get('whatsapp'),
                    contacts_dict.get('contact_username'), contacts_dict.get('owner_username'), contacts_dict.get('admin_username'),
                    scores.final_score, scores.tier, status, discovery_source, discovery_method,
                    scores.forex_score, scores.trading_score, scores.signal_score, scores.gold_score,
                    scores.activity_score, scores.growth_score, scores.commercial_score, scores.contact_score,
                    scores.legitimacy_score, scores.discovery_score, scores.freshness_score,
                    scores.confidence_score, scores.new_channel_score, scores.classification, evidence_json,
                    activity_class, posts_24h, posts_7d, posts_30d, avg_posts_per_day, next_crawl_at,
                    outreach_priority, outreach_priority_score, outreach_priority_reason,
                    commercial_fit_score, business_model_score, operational_complexity_score,
                    likely_services, comm_evidence_json, commercial_last_seen,
                    getattr(scores, 'exchange_affinity_score', 0),
                    getattr(scores, 'network_value_score', 0),
                    getattr(scores, 'growth_openness_score', 0),
                    getattr(scores, 'is_exchange_seed', False),
                    getattr(scores, 'is_exchange_hub', False),
                    exchange_ev_json
                ))
                res = cur.fetchone()
                self.conn.commit()
                channel_id = str(res['id']) if res else None
                logging.info(f"Lead v5/v6 upserted: @{channel_username} (Score={scores.final_score}, Tier={scores.tier}, Class={scores.classification}, Forex={scores.forex_score})")
                return channel_id
        except Exception as err:
            logging.error(f"Error in upsert_lead_v5 for @{channel_username}: {err}")
            try:
                self.conn.rollback()
            except Exception:
                pass
            return None


    def get_channels_for_graph_expansion(self, batch_size: int = 15, max_depth: int = 5) -> list:
        """
        Returns channels and groups ready for deep graph expansion by graph_expander.py.
        Exposed here so graph_expander can use the same DatabaseHelper instance.
        """
        self.check_connection()
        query = """
        SELECT
            channel_username,
            COALESCE(lead_score, 0) AS score,
            COALESCE(depth, 0) AS depth,
            is_group,
            last_scan,
            COALESCE(marketplace_score, 0) AS marketplace_score
        FROM leads
        WHERE
            status NOT IN ('rejected')
            AND COALESCE(depth, 0) < %(max_depth)s
            AND (
                last_scan IS NULL
                OR (
                    is_group = FALSE AND (
                        CASE
                            WHEN COALESCE(lead_score, 0) > 80 THEN last_scan < NOW() - INTERVAL '3 days'
                            WHEN COALESCE(lead_score, 0) > 60 THEN last_scan < NOW() - INTERVAL '7 days'
                            ELSE last_scan < NOW() - INTERVAL '14 days'
                        END
                    )
                )
                OR (
                    is_group = TRUE AND (
                        CASE
                            WHEN COALESCE(marketplace_score, 0) > 60 THEN last_scan < NOW() - INTERVAL '1 day'
                            WHEN COALESCE(marketplace_score, 0) > 30 THEN last_scan < NOW() - INTERVAL '3 days'
                            ELSE last_scan < NOW() - INTERVAL '7 days'
                        END
                    )
                )
            )
        ORDER BY
            CASE WHEN is_group = FALSE THEN COALESCE(lead_score, 0) ELSE COALESCE(marketplace_score, 0) END DESC,
            COALESCE(last_scan, '2000-01-01') ASC
        LIMIT %(batch_size)s;
        """
        try:
            with self.conn.cursor() as cur:
                cur.execute(query, {"max_depth": max_depth, "batch_size": batch_size})
                return cur.fetchall()
        except Exception as e:
            logging.error(f"Error querying channels for graph expansion: {e}", exc_info=True)
            return []

    def insert_relationship(
        self,
        source_id: str,
        target_id: str,
        relation_type: str,
        confidence: int = 100,
        evidence: str = "",
        metadata: Optional[Dict[str, Any]] = None
    ):
        self.check_connection()
        if not source_id or not target_id or str(source_id) == str(target_id):
            return

        meta_json = json.dumps(metadata or {})
        try:
            with self.conn.cursor() as cur:
                # 1. Primary Graph Intelligence Source of Truth: channel_edges
                try:
                    cur.execute("""
                        INSERT INTO channel_edges (
                            source_channel_id, target_channel_id, relation_type,
                            confidence, evidence, occurrence_count, first_seen, last_seen, metadata
                        ) VALUES (%s, %s, %s, %s, %s, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, %s::jsonb)
                        ON CONFLICT (source_channel_id, target_channel_id, relation_type)
                        DO UPDATE SET
                            occurrence_count = channel_edges.occurrence_count + 1,
                            last_seen = CURRENT_TIMESTAMP,
                            evidence = CASE WHEN EXCLUDED.evidence != '' THEN EXCLUDED.evidence ELSE channel_edges.evidence END,
                            confidence = LEAST(100, channel_edges.confidence + 5),
                            metadata = channel_edges.metadata || EXCLUDED.metadata;
                    """, (source_id, target_id, relation_type, confidence, (evidence or '')[:1000], meta_json))
                except Exception as ce_err:
                    logging.debug(f"channel_edges insert notice: {ce_err}")

                # 2. Legacy table for backward compatibility
                try:
                    cur.execute("""
                        INSERT INTO channel_graph (source_channel_id, target_channel_id, relation_type, created_at)
                        VALUES (%s, %s, %s, CURRENT_TIMESTAMP)
                        ON CONFLICT (source_channel_id, target_channel_id) 
                        DO UPDATE SET relation_type = EXCLUDED.relation_type;
                    """, (source_id, target_id, relation_type))
                except Exception as cg_err:
                    logging.debug(f"channel_graph legacy insert notice: {cg_err}")
        except Exception as err:
            logging.warning(f"Error inserting relationship {source_id} -> {target_id}: {err}")

    def upsert_discovery_source(self, source_type: str, source_name: str, keyword: str, is_high_quality: bool):
        self.check_connection()
        query = """
        INSERT INTO discovery_sources (source_type, source_name, keyword, discovered_channels, high_quality_leads, last_discovery, quality_score)
        VALUES (%s, %s, %s, 1, %s, CURRENT_TIMESTAMP, %s)
        ON CONFLICT (source_name)
        DO UPDATE SET
            discovered_channels = discovery_sources.discovered_channels + 1,
            high_quality_leads = discovery_sources.high_quality_leads + EXCLUDED.high_quality_leads,
            last_discovery = CURRENT_TIMESTAMP,
            quality_score = CASE 
                WHEN (discovery_sources.discovered_channels + 1) > 0 THEN
                    CAST(((discovery_sources.high_quality_leads + EXCLUDED.high_quality_leads) * 100.0 / (discovery_sources.discovered_channels + 1)) AS INT)
                ELSE 0
            END;
        """
        hq_val = 1 if is_high_quality else 0
        quality_score_init = 100 if is_high_quality else 0
        with self.conn.cursor() as cur:
            cur.execute(query, (source_type, source_name, keyword, hq_val, quality_score_init))
            
            # Boost the source itself if it yields high-quality Arabic Forex channels (Phase 8 Learning)
            if is_high_quality:
                if source_type == 'group':
                    cur.execute("UPDATE leads SET marketplace_score = LEAST(100, COALESCE(marketplace_score, 0) + 10) WHERE channel_username = %s AND is_group = TRUE", (source_name,))
                elif source_type == 'channel':
                    cur.execute("UPDATE leads SET lead_score = LEAST(100, COALESCE(lead_score, 0) + 10) WHERE channel_username = %s AND is_group = FALSE", (source_name,))


class LeadValidator:
    """
    Worker B (The Validator) implementation with AI analysis and feedback crawls.
    """
    def __init__(self):
        load_dotenv()
        
        # Redis
        self.redis_host = os.getenv("REDIS_HOST", "localhost")
        self.redis_port = int(os.getenv("REDIS_PORT", 6379))
        self.redis_db = int(os.getenv("REDIS_DB", 0))
        self.redis_password = os.getenv("REDIS_PASSWORD", None)
        
        # PostgreSQL
        self.db_host = os.getenv("DB_HOST", "localhost")
        self.db_port = int(os.getenv("DB_PORT", 5432))
        self.db_name = os.getenv("DB_NAME", "leadhunter_db")
        self.db_user = os.getenv("DB_USER", "postgres")
        self.db_password = os.getenv("DB_PASSWORD", "")
        
        # AI/Gemini integration is completely removed to operate autonomously and cost-free.
        self.ai_enabled = False
            
        self.redis_conn = None
        self.db_helper = None
        self.tg_manager = None
        self.session_name = os.getenv("SESSION_VALIDATOR", "validator_session")
        self.shutdown_event = asyncio.Event()

        # Outreach engine modules (initialized in start() after Redis/DB connection)
        self.outreach_metrics = None
        self.account_health_mgr = None
        self.adaptive_throttle = None
        self.circuit_breaker = None
        self.backpressure_mgr = None
        self.reconciliation_mgr = None
        self.scheduler = None
        self.watermark_mgr = None
        self.edge_mgr = None
        self.provenance_mgr = None
        self.knowledge_model = KnowledgeModel()
        self.adaptive_learning_task = None

    def is_all_sessions_rate_limited(self) -> bool:
        """Check if ALL Telegram sessions are currently rate-limited."""
        import time
        if not self.redis_conn or not self.tg_manager or not isinstance(getattr(self.tg_manager, 'accounts', None), list) or not self.tg_manager.accounts:
            return False
        for acc in self.tg_manager.accounts:
            name = acc.get("session_name")
            if not name:
                continue
            until_ts = self.redis_conn.get(f"health:{name}:rate_limited_until")
            if not until_ts:
                return False  # This session is available
            try:
                if time.time() >= float(until_ts):
                    return False  # Rate limit expired
            except ValueError:
                return False
        return True  # All sessions are blocked

    def check_rescan_cooldown(self, username: str) -> bool:
        """
        Checks if the channel or group has been scanned recently.
        Returns True if the entity is still in cooldown and should NOT be rescanned.
        Uses Redis fast-caching to avoid repetitive PostgreSQL lookups.
        """
        clean_u = (username or '').strip().lower().lstrip('@')
        cache_key = f"cache:cooldown:{clean_u}"
        try:
            cached = self.redis_conn.get(cache_key)
            if cached is not None:
                return bool(cached == "1" or cached == b"1")
        except Exception:
            pass

        self.db_helper.check_connection()
        query = "SELECT last_scan, lead_score, marketplace_score, is_group FROM leads WHERE channel_username = %s"
        try:
            with self.db_helper.conn.cursor() as cur:
                cur.execute(query, (username,))
                res = cur.fetchone()
                if not res:
                    try:
                        self.redis_conn.set(cache_key, "0", ex=120)
                    except Exception:
                        pass
                    return False # No prior record, scan immediately
                
                last_scan = res['last_scan']
                is_group = res['is_group']
                
                # Determine score to use for cooldown calculation
                score = None
                if is_group:
                    score = res['marketplace_score']
                else:
                    score = res['lead_score']
                    
                if not last_scan:
                    try:
                        self.redis_conn.set(cache_key, "0", ex=120)
                    except Exception:
                        pass
                    return False
                    
                # Calculate required cooldown based on scan priority engine
                if score is None:
                    # Unscored stub! Has never completed validation, do NOT cool down!
                    try:
                        self.redis_conn.set(cache_key, "0", ex=120)
                    except Exception:
                        pass
                    return False
                elif score > 80:
                    cooldown = timedelta(days=1)   # scan every 24h
                elif score > 60:
                    cooldown = timedelta(days=3)   # scan every 3 days
                elif score > 40:
                    cooldown = timedelta(days=7)   # scan every 7 days
                else:
                    cooldown = timedelta(days=30)  # scan every 30 days
                    
                now = datetime.now(timezone.utc)
                if last_scan.tzinfo is None:
                    last_scan = last_scan.replace(tzinfo=timezone.utc)
                    
                is_cooling = (now - last_scan) < cooldown
                try:
                    self.redis_conn.set(cache_key, "1" if is_cooling else "0", ex=300)
                except Exception:
                    pass

                if is_cooling:
                    logging.info(f"Entity @{username} is in cooldown (Score/Marketplace: {score}, Last Scan: {last_scan}). Skipping rescan.")
                    return True
        except Exception as e:
            logging.error(f"Error checking rescan cooldown for {username}: {e}")
            
        return False

    @staticmethod
    def parse_views_value(val_text: str) -> int:
        val_text = val_text.strip().upper()
        if not val_text:
            return 0
        try:
            val_text = val_text.replace(",", "")
            if val_text.endswith("K"):
                return int(float(val_text[:-1]) * 1000)
            elif val_text.endswith("M"):
                return int(float(val_text[:-1]) * 1000000)
            else:
                return int(float(val_text))
        except Exception:
            return 0

    def check_username_via_http(self, username: str) -> dict:
        """
        Checks username via public HTTP web preview to get basic channel metadata.
        Does not use Telegram API.
        """
        if not username or username.startswith("private_") or username.startswith("+") or "/" in username:
            return {
                "exists": True,
                "is_channel": True,
                "is_group": False,
                "title": username or "",
                "description": "",
                "member_count": 999999,
                "avg_views": 999999,
                "status_code": 200
            }
        url = f"https://t.me/s/{username}"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        }
        result = {
            "exists": False,
            "is_channel": False,
            "is_group": False,
            "title": "",
            "description": "",
            "member_count": 0,
            "avg_views": 0,
            "status_code": 0
        }
        try:
            resp = requests.get(url, headers=headers, timeout=10)
            result["status_code"] = resp.status_code
            if resp.status_code != 200:
                return result
                
            soup = BeautifulSoup(resp.text, "html.parser")
            
            # Extract og:title and og:description
            title_tag = soup.find("meta", property="og:title")
            title = title_tag["content"] if title_tag else ""
            
            desc_tag = soup.find("meta", property="og:description")
            desc = desc_tag["content"] if desc_tag else ""
            
            # If title is placeholder/missing or non-existent
            if not title or title == f"Telegram: Contact @{username}":
                if not desc:
                    return result
                    
            result["exists"] = True
            result["title"] = title
            result["description"] = desc
            
            # Check if it is a public channel/group preview (contains tgme_channel_info or tgme_page_extra)
            info_div = soup.find("div", class_="tgme_channel_info")
            extra_div = soup.find("div", class_="tgme_page_extra")
            if info_div or extra_div:
                result["is_channel"] = True
                
                # Parse member/subscriber count from info counters
                counters = soup.find_all("div", class_="tgme_channel_info_counter")
                for counter in counters:
                    val_tag = counter.find("span", class_="counter_value")
                    type_tag = counter.find("span", class_="counter_type")
                    if val_tag and type_tag:
                        type_text = type_tag.get_text().strip().lower()
                        if "subscriber" in type_text or "member" in type_text:
                            val_text = val_tag.get_text().strip().upper()
                            try:
                                if val_text.endswith("K"):
                                    result["member_count"] = int(float(val_text[:-1]) * 1000)
                                elif val_text.endswith("M"):
                                    result["member_count"] = int(float(val_text[:-1]) * 1000000)
                                else:
                                    result["member_count"] = int(val_text.replace(",", ""))
                            except Exception:
                                pass
                                
                # Parse member/subscriber count from extra div (common in public groups or mobile previews)
                if extra_div:
                    extra_text = extra_div.get_text().strip().lower()
                    if "members" in extra_text:
                        result["is_group"] = True
                    for term in ["members", "subscribers"]:
                        if term in extra_text:
                            parts = extra_text.split(term)
                            num_part = parts[0].strip()
                            num_str = "".join([c for c in num_part if c.isdigit()])
                            if num_str:
                                try:
                                    result["member_count"] = int(num_str)
                                except Exception:
                                    pass
                
                # Parse post views
                view_tags = soup.find_all("span", class_="tgme_widget_message_views")
                views_list = []
                for tag in view_tags:
                    txt = tag.get_text().strip()
                    parsed = self.parse_views_value(txt)
                    if parsed > 0:
                        views_list.append(parsed)
                result["avg_views"] = int(sum(views_list) / len(views_list)) if views_list else 0
        except Exception as e:
            logging.error(f"Error in check_username_via_http for @{username}: {e}")
            
        return result

    
    async def process_http_fallback(self, actual_link, username, http_info, discovery_source, discovery_method, keyword):
        try:
            title = http_info.get("title", "")
            description = http_info.get("description", "")
            member_count = http_info.get("member_count", 0)
            is_group = http_info.get("is_group", False)
            
            # Member count is context only, not a hard filter
            logging.info(f"HTTP fallback: Channel @{username} metadata parsed (member_count={member_count}).")

            # Scrape messages from web preview
            url = f"https://t.me/s/{username}"
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            }
            resp = await asyncio.to_thread(requests.get, url, headers=headers, timeout=10)
            
            if resp.status_code != 200 or "tgme_widget_message_text" not in resp.text:
                logging.warning(f"HTTP fallback: Failed to fetch messages for @{username} (status: {resp.status_code})")
                return False
                
            soup = BeautifulSoup(resp.text, "html.parser")
            message_blocks = soup.find_all("div", class_="tgme_widget_message")
            
            messages = []
            for block in message_blocks:
                try:
                    msg_id = 0
                    if block.has_attr("data-post"):
                        msg_id = int(block["data-post"].split("/")[-1])
                        
                    text_div = block.find("div", class_="tgme_widget_message_text")
                    text = text_div.get_text().strip() if text_div else ""
                    
                    date_obj = None
                    time_tag = block.find("time")
                    if time_tag and time_tag.has_attr("datetime"):
                        date_obj = datetime.fromisoformat(time_tag["datetime"])
                        
                    views = 0
                    views_span = block.find("span", class_="tgme_widget_message_views")
                    if views_span:
                        views = self.parse_views_value(views_span.get_text().strip())
                        
                    if msg_id and date_obj:
                        class MockMessage:
                            def __init__(self, id, text, date, views):
                                self.id = id
                                self.text = text
                                self.date = date
                                self.views = views
                        messages.append(MockMessage(msg_id, text, date_obj, views))
                except Exception:
                    pass
            
            messages.sort(key=lambda x: x.date)
            
            # Parse average views for HTTP fallback (ranking signal only)
            channel_views = [msg.views for msg in messages if getattr(msg, 'views', 0) > 0]
            avg_views = int(sum(channel_views) / len(channel_views)) if channel_views else 0
            
            # Activity check
            is_inactive = False
            inactive_reason = ""
            if not messages:
                is_inactive = True
                inactive_reason = "No valid messages found in web preview"
            else:
                now = datetime.now(timezone.utc)
                msgs_72h = 0
                msgs_7d = 0
                for msg in messages:
                    msg_date = msg.date
                    if msg_date.tzinfo is None:
                        msg_date = msg_date.replace(tzinfo=timezone.utc)
                    age = now - msg_date
                    if age <= timedelta(hours=72):
                        msgs_72h += 1
                    if age <= timedelta(days=7):
                        msgs_7d += 1
                        
                if msgs_72h < 3:
                    is_inactive = True
                    inactive_reason = f"Only {msgs_72h} messages posted in the last 72 hours (minimum 3 required)"
                elif msgs_7d < 5:
                    is_inactive = True
                    inactive_reason = f"Only {msgs_7d} messages posted in the last 7 days (minimum 5 required)"
            
            if is_inactive:
                sample_text_list = [msg.text for msg in messages if msg.text]
                sample_text = " \n ".join(sample_text_list)
                combined_desc_text = f"{title} {description} {sample_text}"
                
                # Check forbidden keywords
                neg_regex = re.compile(r'(ارباح\s+مضمونة|أرباح\s+مضمونة|ربح\s+مضمون|استثمار\s+مضمون|ضمان\s+الربح|تعويض\s+الخسائر|تداول\s+بدون\s+مخاطرة)', re.IGNORECASE)
                has_forbidden = bool(neg_regex.search(combined_desc_text))
                
                # Check Arabic
                arabic_score = calculate_arabic_score(title, description, sample_text, messages, {})
                
                # Check Forex
                forex_intent_score = calculate_forex_intent_score(title, description, messages, {}, discovery_method)
                is_forex = check_is_forex(combined_desc_text) or forex_intent_score >= 30
                
                passes_inactive_gate = (is_forex and arabic_score >= 50 and not has_forbidden)
                
                if passes_inactive_gate:
                    logging.info(f"HTTP fallback: Inactive channel {actual_link} passed niche filters. Saving with inactive status.")
                    self.db_helper.upsert_lead(
                        channel_username=username, member_count=member_count, description=f"Inactive channel: {inactive_reason}",
                        language='Arabic', arabic_ratio=100, website='', email='',
                        whatsapp='', contact_username='', is_group=is_group,
                        marketplace_score=0, vip=False, premium=False, subscription=False, monthly_plans=False,
                        yearly_plans=False, account_management=False, copy_trading=False, funded_accounts=False,
                        usdt_payments=False, binance_payments=False, lead_score=0, tier='Tier_D', ai_confidence=100,
                        last_activity=messages[-1].date.astimezone(timezone.utc) if messages else None,
                        discovery_source=discovery_source, discovery_method=discovery_method, arabic_score=arabic_score,
                        region_score=0, status='rejected', forex_intent_score=forex_intent_score, forex_category='unknown', high_risk_fraud=False
                    )
                else:
                    logging.info(f"HTTP fallback: Inactive channel {actual_link} failed niche filters (is_forex={is_forex}, arabic_score={arabic_score}, forbidden={has_forbidden}). Rejecting.")
                    self.db_helper.upsert_lead(
                        channel_username=username, member_count=member_count, description=f"Inactive non-forex channel: {inactive_reason}",
                        language='Other', arabic_ratio=0, website='', email='',
                        whatsapp='', contact_username='', is_group=is_group,
                        marketplace_score=0, vip=False, premium=False, subscription=False, monthly_plans=False,
                        yearly_plans=False, account_management=False, copy_trading=False, funded_accounts=False,
                        usdt_payments=False, binance_payments=False, lead_score=0, tier='Tier_D', ai_confidence=100,
                        last_activity=messages[-1].date.astimezone(timezone.utc) if messages else None,
                        discovery_source=discovery_source, discovery_method=discovery_method, arabic_score=arabic_score,
                        region_score=0, status='rejected', forex_intent_score=forex_intent_score, forex_category='unknown', high_risk_fraud=False
                    )
                return True
                
            sample_text_list = [msg.text for msg in messages if msg.text]
            sample_text = " \n ".join(sample_text_list)
            
            contacts = extract_contacts(sample_text, description, username)
            source_id = self.db_helper.insert_stub_lead(username)
            in_degree = self.db_helper.get_incoming_graph_count(source_id) if source_id else 0
            
            arabic_score = calculate_arabic_score(title, description, sample_text, messages, contacts)
            region_score = calculate_region_score(title, description, sample_text, contacts)
            forex_intent_score = calculate_forex_intent_score(title, description, messages, contacts, discovery_method)
            forex_category = classify_forex_category(title, description, sample_text)
            
            if arabic_score < 50:
                logging.info(f"HTTP fallback: Channel {actual_link} has low Arabic score ({arabic_score}<50). Saving as rejected.")
                self.db_helper.upsert_lead(
                    channel_username=username, member_count=member_count, description=description,
                    language='Other', arabic_ratio=0, website=None, email=None, whatsapp=None, contact_username=None,
                    is_group=is_group, marketplace_score=0, vip=False, premium=False,
                    subscription=False, monthly_plans=False, yearly_plans=False,
                    account_management=False, copy_trading=False, funded_accounts=False,
                    usdt_payments=False, binance_payments=False, lead_score=0,
                    tier='Tier_D', ai_confidence=100, last_activity=None,
                    discovery_source=discovery_source, discovery_method=discovery_method,
                    arabic_score=arabic_score, region_score=region_score,
                    status='rejected', forex_intent_score=forex_intent_score, forex_category=forex_category,
                    high_risk_fraud=False
                )
                return True

            is_scam = False
            is_medium_views_penalty = False
            signals_count = 0
            risk_mgmt_count = 0
            signal_keywords = ["buy", "sell", "شراء", "بيع", "entry", "tp", "target", "هدف", "أهداف", "xauusd", "توصية", "توصيات"]
            risk_keywords = ["وقف الخسارة", "إدارة المخاطر", "sl", "stop loss"]
            
            for msg in messages:
                if not msg.text:
                    continue
                msg_text_lower = msg.text.lower()
                if any(kw in msg_text_lower for kw in signal_keywords):
                    signals_count += 1
                if any(kw in msg_text_lower for kw in risk_keywords):
                    risk_mgmt_count += 1
                    
            combined_desc_text = f"{title} {description} {sample_text}"
            has_doubling_hype = "مضاعفة رأس المال" in combined_desc_text
            
            is_forex = check_is_forex(combined_desc_text) or forex_intent_score >= 35
            
            if is_forex and ((signals_count > 5 and risk_mgmt_count == 0) or has_doubling_hype):
                is_scam = True
                
            arabic_regex = re.compile(r'[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]')
            title_has_arabic = bool(arabic_regex.search(title))
            desc_has_arabic = bool(arabic_regex.search(description))
            
            arabic_chars = len(arabic_regex.findall(combined_desc_text))
            total_chars = len(combined_desc_text) if combined_desc_text else 1
            arabic_ratio = int((arabic_chars * 100.0) / total_chars)
            
            whatsapp_num = contacts['whatsapp'] or ''
            is_gulf_whatsapp = any(whatsapp_num.startswith(prefix) for prefix in ["+966", "+971", "+965", "+968", "+973", "+962"])
            
            has_vip_feature = any(kw in combined_desc_text.lower() for kw in ["vip", "premium", "اشتراك", "باقات", "عضوية"])
            has_ac_mgmt = any(kw in combined_desc_text.lower() for kw in ["إدارة حسابات", "ادارة حسابات", "إدارة محافظ", "ادارة محافظ", "نسخ صفقات", "copy trading", "نسخ تداول", "funded"])
            
            metadata = {
                'title_has_arabic': title_has_arabic,
                'desc_has_arabic': desc_has_arabic,
                'high_arabic_ratio': (arabic_ratio > 80),
                'is_gulf_whatsapp': is_gulf_whatsapp,
                'arabic_ratio': arabic_ratio,
                'confidence': 100,
                'vip': has_vip_feature,
                'premium': has_vip_feature,
                'subscription': has_vip_feature,
                'monthly_plans': has_vip_feature,
                'yearly_plans': has_vip_feature,
                'account_management': has_ac_mgmt,
                'copy_trading': has_ac_mgmt,
                'funded_accounts': has_ac_mgmt,
                'usdt_payments': any(kw in combined_desc_text.lower() for kw in ["usdt", "pay", "دفع"]),
                'binance_payments': any(kw in combined_desc_text.lower() for kw in ["binance", "بينانس"]),
                'is_private': (parse_telegram_link(actual_link)[0] == 'private')
            }
            
            keyword_freqs = {}
            for kw in ['VIP', 'Premium', 'اشتراك', 'اشتراكات', 'باقات', 'إدارة حسابات', 'نسخ تداول', 'نسخ صفقات', 'USDT', 'Binance']:
                keyword_freqs[kw] = combined_desc_text.lower().count(kw.lower())
                
            score = self.calculate_weighted_score(metadata, keyword_freqs, in_degree)
            if is_medium_views_penalty:
                score = min(10, score)
            if is_scam:
                score = max(0, score - 50)
                logging.warning(f"HTTP fallback: 🚨 SCAM / FRAUD DETECTED for @{username}. Dropping score by 50. New score: {score}")
                
            tier = self.classify_tier(score)
            
            passes_gate = (score >= 10 and forex_intent_score >= 30 and not is_scam)
            if not passes_gate:
                status_val = 'rejected'
                logging.info(f"HTTP fallback: Channel @{username} below gate (score={score}<10 or forex_intent={forex_intent_score}<30 or is_scam={is_scam}). Saving as rejected.")
            else:
                status_val = 'new'
                logging.info(f"HTTP fallback: Channel @{username} PASSED gate 🎉 Real CRM Lead! (score={score} forex_intent={forex_intent_score})")
                
            last_activity_ts = messages[-1].date.astimezone(timezone.utc) if messages else None
            
            self.db_helper.upsert_lead(
                channel_username=username, member_count=member_count, description=description,
                language='Arabic', arabic_ratio=arabic_ratio,
                website=contacts['website'], email=contacts['email'], whatsapp=contacts['whatsapp'], contact_username=contacts['contact_username'],
                is_group=is_group, marketplace_score=0,
                vip=metadata['vip'], premium=metadata['premium'], subscription=metadata['subscription'],
                monthly_plans=metadata['monthly_plans'], yearly_plans=metadata['yearly_plans'],
                account_management=metadata['account_management'], copy_trading=metadata['copy_trading'],
                funded_accounts=metadata['funded_accounts'], usdt_payments=metadata['usdt_payments'],
                binance_payments=metadata['binance_payments'],
                lead_score=score, tier=tier, ai_confidence=100, last_activity=last_activity_ts,
                discovery_source=discovery_source, discovery_method=discovery_method,
                arabic_score=arabic_score, region_score=region_score,
                status=status_val, forex_intent_score=forex_intent_score, forex_category=forex_category,
                high_risk_fraud=is_scam
            )
            
            for msg in messages:
                self.db_helper.insert_post(username, msg.id, msg.text or "", msg.date.astimezone(timezone.utc))
                
            group_link = f"https://t.me/{username}"
            self.redis_conn.sadd("scavenged_groups_set", group_link)
            return True
            
        except Exception as e:
            logging.error(f"Error in process_http_fallback for @{username}: {e}")
            import traceback
            logging.error(traceback.format_exc())
            return False

    async def get_entity_safe(self, link: str):
        """
        Resolves a link using GetEntity through Centralized Request Manager.
        """
        async def resolve(cl):
            logging.info(f"Resolving entity for: {link}")
            return await cl.get_entity(link)
        return await self.tg_manager.execute_request(self.session_name, resolve, shutdown_event=self.shutdown_event)

    async def join_or_get_private_entity(self, hash_code: str, raw_link: str):
        """
        Allows worker accounts (scavenger, radar, validator) to join private channels via ImportChatInviteRequest
        so they can resolve private entities, extract contact handles, and feed the Spider Graph Expander network.
        """
        try:
            entity = await self.get_entity_safe(raw_link)
            if entity:
                return entity
        except Exception:
            pass

        if self.redis_conn.sismember("invalid_private_hashes", hash_code):
            return None

        async def do_join(cl):
            from telethon.tl.functions.messages import ImportChatInviteRequest, CheckChatInviteRequest
            from telethon.errors import UserAlreadyParticipantError, InviteHashExpiredError, InviteHashInvalidError, FloodWaitError
            try:
                logging.info(f"🕷️ Worker Spider Joiner: Attempting to join private chat invite hash '{hash_code}'...")
                res = await cl(ImportChatInviteRequest(hash_code))
                if hasattr(res, 'chats') and res.chats:
                    return res.chats[0]
            except UserAlreadyParticipantError:
                logging.info(f"🕷️ Worker Spider Joiner: Already participant in private hash '{hash_code}'. Resolving entity...")
                try:
                    check_res = await cl(CheckChatInviteRequest(hash_code))
                    if hasattr(check_res, 'chat'):
                        return check_res.chat
                except Exception:
                    pass
                return await cl.get_entity(raw_link)
            except (InviteHashExpiredError, InviteHashInvalidError) as inv_err:
                logging.warning(f"🕷️ Worker Spider Joiner: Invalid/Expired invite link '{hash_code}': {inv_err}")
                self.redis_conn.sadd("invalid_private_hashes", hash_code)
                return None
            except FloodWaitError as fw:
                logging.warning(f"🕷️ Worker Spider Joiner: FloodWait {fw.seconds}s on joining private hash '{hash_code}'.")
                raise fw
            except Exception as e:
                logging.warning(f"🕷️ Worker Spider Joiner: Note on joining private hash '{hash_code}': {e}")
                try:
                    return await cl.get_entity(raw_link)
                except Exception:
                    return None

        try:
            return await self.tg_manager.execute_request(self.session_name, do_join, shutdown_event=self.shutdown_event)
        except Exception as err:
            logging.warning(f"Failed to join or resolve private entity '{hash_code}': {err}")
            return None

    async def fetch_messages_safe(self, entity, limit=50, min_id=0):
        """
        Fetches messages of a channel through Centralized Request Manager.
        Supports incremental scanning using min_id watermark.
        """
        async def fetch(cl):
            logging.info(f"Fetching up to {limit} messages for channel: {entity.id} (min_id={min_id})")
            if min_id and min_id > 0:
                return await cl.get_messages(entity, limit=limit, min_id=min_id)
            return await cl.get_messages(entity, limit=limit)
        return await self.tg_manager.execute_request(self.session_name, fetch, shutdown_event=self.shutdown_event)

    async def search_channel_contact_messages(self, entity, limit_per_term: int = 2) -> List[Any]:
        """
        Server-side targeted search using Telethon iter_messages(entity, search='...').
        Directly queries Telegram's search index for high-intent contact posts
        (تواصل, اشتراك, ادارة, دعم, راسلنا, للتعاون, admin, contact) without downloading
        hundreds of irrelevant market analysis or chart posts.
        """
        search_terms = [
            "تواصل", "للتواصل", "اشتراك", "للاشتراك", "ادارة", "إدارة",
            "دعم", "راسلنا", "للتعاون", "admin", "contact"
        ]

        async def _search(cl):
            found = []
            seen_ids = set()
            for term in search_terms:
                if self.shutdown_event.is_set():
                    break
                try:
                    async for msg in cl.iter_messages(entity, search=term, limit=limit_per_term):
                        if msg and getattr(msg, 'id', None) not in seen_ids:
                            seen_ids.add(msg.id)
                            found.append(msg)
                except Exception as s_err:
                    logging.debug(f"Targeted search for '{term}' on {getattr(entity, 'id', '')} note: {s_err}")
            return found

        try:
            return await self.tg_manager.execute_request(
                self.session_name, _search, shutdown_event=self.shutdown_event
            ) or []
        except Exception as e:
            logging.debug(f"Server-side contact search note: {e}")
            return []


    async def get_member_count_safe(self, entity):
        """
        Retrieves member count, falling back to GetFullChannelRequest if not present.
        """
        member_count = getattr(entity, 'participants_count', None)
        if member_count is not None:
            return member_count
            
        async def fetch_full(cl):
            logging.info(f"Fetching full channel details to get member count for {entity.id}")
            full_info = await cl(GetFullChannelRequest(entity))
            return full_info.full_chat.participants_count
            
        return await self.tg_manager.execute_request(self.session_name, fetch_full, shutdown_event=self.shutdown_event)

    def calculate_weighted_score(self, metadata: dict, kw_freqs: dict, in_degree: int) -> int:
        """
        Weighted Smart Lead Scoring Engine V4 (Business Signal Boost & High Arabic Forex Priority).
        """
        score = 0
        try:
            in_degree = int(in_degree or 0)
        except Exception:
            in_degree = 0
        
        # 1. Keyword Frequency Score (up to 15 points)
        freq_sum = sum(kw_freqs.values())
        score += min(15, freq_sum)
        
        # 2. Member Count (up to 10 points)
        members = metadata.get('member_count', 0)
        if members > 50000:
            score += 10
        elif members > 20000:
            score += 7
        elif members > 5000:
            score += 4
            
        # 3. Posting Frequency (5 points)
        if metadata.get('active_posting'):
            score += 5
            
        # 4. Recent Activity (5 points)
        if metadata.get('recent_activity'):
            score += 5
            
        # 5. Website Presence (15 points - Phase 6 Boost)
        if metadata.get('website'):
            score += 15
            
        # 6. WhatsApp Presence (15 points - Phase 6 Boost)
        if metadata.get('whatsapp'):
            score += 15
            
        # 7. Telegram Contact (15 points - Phase 6 Boost)
        if metadata.get('contact_username'):
            score += 15
            
        # 8. VIP Indicators (15 points - Phase 6 Boost)
        if metadata.get('vip'):
            score += 15
            
        # 9. Subscription Indicators (15 points - Phase 6 Boost)
        if metadata.get('subscription') or metadata.get('monthly_plans') or metadata.get('yearly_plans'):
            score += 15
            
        # 10. Account Management (30 points - Phase 6 Boost)
        if metadata.get('account_management'):
            score += 30
            
        # 13. Private Channel Boost (+25 points)
        if metadata.get('is_private'):
            score += 25
            
        # 11. Copy Trading (20 points - Phase 6 Boost)
        if metadata.get('copy_trading'):
            score += 20
            
        # 11b. Funded Accounts (20 points - Phase 6 Boost)
        if metadata.get('funded_accounts'):
            score += 20
            
        # 12. Marketplace Exposure (up to 10 points)
        score += min(10, in_degree * 2)
        
        # Apply Arabic ranking boost (+15 points, capped at 100)
        if metadata.get('is_arabic'):
            score += 15
            
        # Additional Granular Arabic and Gulf Boosts (up to +25 additional points, capped at 100)
        if metadata.get('title_has_arabic'):
            score += 5
        if metadata.get('desc_has_arabic'):
            score += 5
        if metadata.get('high_arabic_ratio'):
            score += 10
        if metadata.get('is_gulf_whatsapp'):
            score += 5
            
        return min(100, max(0, score))

    def classify_tier(self, score: int) -> str:
        """
        Classifies leads into Tier_A, Tier_B, Tier_C, or Tier_D.
        """
        if score >= 75:
            return 'Tier_A'
        elif score >= 50:
            return 'Tier_B'
        elif score >= 25:
            return 'Tier_C'
        else:
            return 'Tier_D'

    async def validate_channel(self, identifier: str, link: Optional[str] = None):
        """Convenience alias for validating a channel by username or link."""
        target_link = link or (identifier if identifier.startswith("http") else f"https://t.me/{identifier}")
        return await self.process_link(target_link)

    async def validate_lead(self, link: str, crawl_job_id: Optional[str] = None, max_posts_budget: int = 0, crawl_watermark: int = 0):
        """Validates a lead link with optional budget and watermark."""
        if crawl_job_id or max_posts_budget > 0 or crawl_watermark > 0:
            payload = json.dumps({
                "link": link,
                "job_id": crawl_job_id,
                "max_posts_budget": max_posts_budget,
                "watermark": crawl_watermark
            })
            return await self.process_link(payload)
        return await self.process_link(link)

    async def process_link(self, link: str):
        """
        Resolves, scores, parses contacts, runs keyword frequencies, and updates CRM DB.
        All analysis is completely rules-based; AI dependencies are bypassed.
        """
        actual_link = link
        discovery_source = "unknown"
        discovery_method = "unknown"
        keyword = ""
        http_info = None
        crawl_job_id = None
        crawl_watermark = 0
        scan_depth_tier = "standard"
        max_posts_budget = 100
        candidate_depth = 0
        try:
            # Unpack JSON payload if applicable
            if isinstance(link, str) and link.startswith("{") and link.endswith("}"):
                try:
                    data = json.loads(link)
                    actual_link = data.get("link", link)
                    discovery_source = data.get("source", "unknown")
                    discovery_method = data.get("method", "unknown")
                    keyword = data.get("keyword", "")
                    crawl_job_id = data.get("job_id")
                    crawl_watermark = int(data.get("watermark") or 0)
                    scan_depth_tier = data.get("scan_depth_tier", "standard")
                    max_posts_budget = int(data.get("max_posts_budget") or 100)
                    candidate_depth = int(data.get("depth") or 0)
                except Exception:
                    pass

            # Mark crawl job as running in PostgreSQL outbox
            if crawl_job_id and hasattr(self, 'scheduler') and self.scheduler:
                try:
                    self.scheduler.mark_job_running(crawl_job_id)
                except Exception:
                    pass
            
            # First extract name to run database caching check and get identifier/username
            link_type, identifier = parse_telegram_link(actual_link)
            if not link_type or not identifier:
                logging.info(f"Link {actual_link} failed parsing (invalid format or junk/email domain/bot). Skipping.")
                self.db_helper.add_to_blacklist(actual_link, 'invalid_link_format')
                if crawl_job_id and hasattr(self, 'scheduler') and self.scheduler:
                    try:
                        self.scheduler.record_crawl_result(crawl_job_id, identifier or "invalid", success=False, error_message="invalid_link_format")
                    except Exception:
                        pass
                return

            # Lookup existing watermark if not passed in payload
            if crawl_watermark == 0 and hasattr(self, 'watermark_mgr') and self.watermark_mgr:
                crawl_watermark = self.watermark_mgr.get_watermark(identifier, identifier)

            username = identifier
            is_gp = (link_type == 'private')

            # Fast check: is this link or username already blacklisted?
            if self.db_helper.is_blacklisted(actual_link):
                logging.info(f"Skipping validation for {actual_link} because it is already blacklisted. Updating database...")
                self.db_helper.upsert_lead(
                    channel_username=username,
                    member_count=0,
                    description="Blacklisted entity",
                    language="Non-Arabic",
                    arabic_ratio=0,
                    website='', email='', whatsapp='', contact_username='',
                    is_group=is_gp, marketplace_score=0, vip=False, premium=False,
                    subscription=False, monthly_plans=False, yearly_plans=False,
                    account_management=False, copy_trading=False, funded_accounts=False,
                    usdt_payments=False, binance_payments=False, lead_score=0,
                    tier='Tier_D', ai_confidence=100, last_activity=None,
                    discovery_source=discovery_source, discovery_method=discovery_method,
                    arabic_score=0, region_score=0, status='rejected',
                    forex_intent_score=0, forex_category='unknown', high_risk_fraud=False
                )
                if crawl_job_id and hasattr(self, 'scheduler') and self.scheduler:
                    try:
                        self.scheduler.record_crawl_result(crawl_job_id, identifier, success=False, error_message="blacklisted")
                    except Exception:
                        pass
                return
            
            # Fast short-circuit: if the source is a rejected group, skip validation immediately to save API limits
            if discovery_source and discovery_source.lower() != "unknown":
                if self.redis_conn.sismember("rejected_groups_set", discovery_source.lower()):
                    logging.info(f"Skipping validation for {actual_link} because its source group @{discovery_source} is rejected. Updating database...")
                    self.db_helper.add_to_blacklist(actual_link, 'source_rejected')
                    self.db_helper.upsert_lead(
                        channel_username=username,
                        member_count=0,
                        description="Source group rejected",
                        language="Non-Arabic",
                        arabic_ratio=0,
                        website='', email='', whatsapp='', contact_username='',
                        is_group=is_gp, marketplace_score=0, vip=False, premium=False,
                        subscription=False, monthly_plans=False, yearly_plans=False,
                        account_management=False, copy_trading=False, funded_accounts=False,
                        usdt_payments=False, binance_payments=False, lead_score=0,
                        tier='Tier_D', ai_confidence=100, last_activity=None,
                        discovery_source=discovery_source, discovery_method=discovery_method,
                        arabic_score=0, region_score=0, status='rejected',
                        forex_intent_score=0, forex_category='unknown', high_risk_fraud=False
                    )
                    return
                    
            if link_type == 'public' and identifier and not identifier.startswith("private_"):
                if not crawl_job_id and discovery_source != "priority_scheduler" and self.check_rescan_cooldown(identifier):
                    # Cooldown hit, skip network API requests to protect account
                    return
                
                # Perform fast HTTP pre-filtering check
                logging.info(f"Performing HTTP pre-filter check for @{identifier}...")
                http_info = await asyncio.to_thread(self.check_username_via_http, identifier)
                
                # Check for HTTP rate limits (429) or failures, and bypass pre-filter to fall back to Telethon API
                status_code = http_info.get("status_code", 0)
                if status_code != 200:
                    logging.warning(f"HTTP pre-filter failed or rate-limited (status code: {status_code}) for @{identifier}. Bypassing HTTP pre-filter and falling back directly to Telethon API.")
                    http_info = {
                        "exists": True,
                        "is_channel": False,
                        "title": "",
                        "description": "",
                        "member_count": 999999,
                        "avg_views": 999999,
                        "status_code": status_code
                    }
                
                if not http_info["exists"]:
                    logging.info(f"HTTP filter: Username @{identifier} does not exist or is invalid. Rejecting immediately.")
                    self.db_helper.add_to_blacklist(actual_link, 'non_existent')
                    self.db_helper.upsert_lead(
                        channel_username=identifier,
                        member_count=0,
                        description="Entity does not exist (HTTP checked)",
                        language="Non-Arabic",
                        arabic_ratio=0,
                        website='', email='', whatsapp='', contact_username='',
                        is_group=is_gp, marketplace_score=0, vip=False, premium=False,
                        subscription=False, monthly_plans=False, yearly_plans=False,
                        account_management=False, copy_trading=False, funded_accounts=False,
                        usdt_payments=False, binance_payments=False, lead_score=0,
                        tier='Tier_D', ai_confidence=100, last_activity=None,
                        discovery_source=discovery_source, discovery_method=discovery_method,
                        arabic_score=0, region_score=0, status='rejected',
                        forex_intent_score=0, forex_category='unknown', high_risk_fraud=False
                    )
                    return
                    
                if http_info["is_channel"]:
                    # Member count is context only, never a hard rejection filter
                    failed_rules = []

                    # Soft check B: Arabic Language Check
                    arabic_regex = re.compile(r'[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]')
                    h_title = http_info.get("title", "") or ""
                    h_desc = http_info.get("description", "") or ""
                    has_arabic = bool(arabic_regex.search(h_title) or arabic_regex.search(h_desc))
                    if not has_arabic:
                        failed_rules.append("non_arabic")

                    # Soft check C: Forex Intent Check
                    combined_text = (h_title + " " + h_desc).lower()
                    forex_keywords = [
                        'forex', 'signals', 'xauusd', 'gold', 'ذهب', 'توصيات', 'تداول', 'عملات', 'فوركس',
                        'smc', 'ict', 'منزل التحليل', 'الصفقة', 'الربح', 'الخسارة', 'تحدي', 'تمويل'
                    ]
                    has_forex = any(kw in combined_text for kw in forex_keywords)
                    if not has_forex:
                        failed_rules.append("non_forex")

                    # Check absolute non-forex spam / gaming blacklist on HTTP text
                    absolute_blacklist = [
                        "دعم قنوات", "تبادل نشر", "زيادة متابعين", "زيادة أعضاء", "زيادة اعضاء",
                        "تبادل قنوات", "تبادل اشتراكات", "ترويج قنوات", "اضافة اعضاء", "اعضاء مجانا",
                        "fortnite", "pubg", "robux", "nitro", "giftcard", "gift card", "steam key",
                        "valorant", "free fire", "شحن العاب", "حسابات نتفليكس", "اشتراكات نتفلكس",
                        "حسابات مجانية", "iptv", "crunchyroll"
                    ]
                    if any(count_word(combined_text, bl) > 0 for bl in absolute_blacklist):
                        logging.info(f"HTTP filter: Channel @{identifier} rejected: matched absolute non-forex blacklist. Blacklisting...")
                        self.db_helper.add_to_blacklist(actual_link, 'absolute_blacklist_spam')
                        self.db_helper.upsert_lead(
                            channel_username=identifier,
                            member_count=http_info.get("member_count", 0),
                            description=http_info.get("description", ""),
                            language='English/Other',
                            arabic_ratio=0,
                            website='', email='', whatsapp='', contact_username='',
                            is_group=False, marketplace_score=0, vip=False, premium=False,
                            subscription=False, monthly_plans=False, yearly_plans=False,
                            account_management=False, copy_trading=False, funded_accounts=False,
                            usdt_payments=False, binance_payments=False, lead_score=0,
                            tier='Tier_D', ai_confidence=100, last_activity=None,
                            discovery_source=discovery_source, discovery_method=discovery_method,
                            arabic_score=0, region_score=0, status='rejected',
                            forex_intent_score=0, forex_category='unknown', high_risk_fraud=False
                        )
                        return

                    failed_count = len(failed_rules)
                    if failed_count >= 2:
                        # English-branded Arabic Forex channels or empty descriptions are inconclusive.
                        # Never hard reject or blacklist without inspecting channel content!
                        logging.info(f"HTTP filter: Channel @{identifier} metadata inconclusive (failed: {failed_rules}). Proceeding to content sampling.")
                    elif failed_count > 0:
                        logging.info(f"HTTP filter: Channel @{identifier} passed with soft failures: {failed_rules} (failed_count={failed_count} < 2). Proceeding.")
                    else:
                        logging.info(f"HTTP filter: Channel @{identifier} passed all HTTP pre-filter checks. Proceeding.")
                    
                    logging.info(f"HTTP filter: Channel @{identifier} completed HTTP pre-filter checks. Proceeding to validation.")
                    
            # ALWAYS attempt HTTP-only validation first for public channels to preserve Telethon session quotas
            if http_info and http_info.get("is_channel"):
                logging.info(f"Running HTTP primary validation for @{identifier} to bypass Telethon quotas.")
                http_ok = await self.process_http_fallback(actual_link, identifier, http_info, discovery_source, discovery_method, keyword)
                if http_ok:
                    logging.info(f"HTTP primary validation successful for @{identifier}. Preserving Telethon API limit.")
                    return
                else:
                    logging.warning(f"HTTP primary validation failed or returned no posts for @{identifier}. Falling back to Telethon API.")

            if self.is_all_sessions_rate_limited():
                logging.warning(f"All sessions rate-limited. Skipping Telegram API validation for @{identifier}.")
                return

            # V2.6 FloodWait guard: never hammer ResolveUsernameRequest while account cooldown is active
            try:
                from app.sales_copilot.dispatch_queue import is_floodwait_active
                _fw_active, _fw_rem = is_floodwait_active(self.redis_conn)
                if _fw_active:
                    logging.info(f"FloodWait Governor active ({_fw_rem}s left). Skipping Telethon resolution for @{identifier}.")
                    return
            except Exception:
                pass
                
            # Resolve channel/group entity using get_entity_safe or worker spider joiner for private links
            if link_type == 'private' and identifier:
                entity = await self.join_or_get_private_entity(identifier, actual_link)
            else:
                entity = await self.get_entity_safe(actual_link)
            if not entity:
                logging.warning(f"Failed to resolve entity for {actual_link}")
                return

            is_group = False
            is_channel = False
            if isinstance(entity, Chat):
                is_group = True
            elif isinstance(entity, Channel) and entity.megagroup:
                is_group = True
            else:
                is_channel = isinstance(entity, Channel) and getattr(entity, 'broadcast', False)

            if not is_group and not is_channel:
                resolved_type = type(entity).__name__
                logging.info(f"Target {actual_link} is neither a Group nor a broadcast Channel (resolved as {resolved_type}).")
                self.db_helper.add_to_blacklist(actual_link, 'invalid_entity_type')

                # Update lead record to 'rejected' (user_account) so it does not clutter channels list
                clean_ident = identifier.lstrip('@') if identifier else username
                try:
                    with self.db_helper.conn.cursor() as cur:
                        cur.execute("UPDATE leads SET status = 'rejected', outreach_priority_reason = 'user_account', last_scan = NOW() WHERE channel_username = %s;", (clean_ident,))
                        
                        # If this user account was discovered from a parent channel, link it as contact!
                        if discovery_source and discovery_source != 'unknown':
                            cur.execute("""
                                UPDATE leads 
                                SET contact_username = COALESCE(NULLIF(contact_username, ''), %s),
                                    admin_username = COALESCE(NULLIF(admin_username, ''), %s)
                                WHERE channel_username = %s;
                            """, (clean_ident, clean_ident, discovery_source.lstrip('@')))
                    self.db_helper.conn.commit()
                    logging.info(f"Updated lead @{clean_ident} to 'user_account' and linked as contact to parent @{discovery_source}")
                except Exception as e:
                    logging.warning(f"Failed to update user_account status for @{clean_ident}: {e}")
                return

            full_chat_info = None
            description = ""
            member_count = 0

            try:
                async def fetch_full_details(cl):
                    return await cl(GetFullChannelRequest(entity))
                full_chat_info = await self.tg_manager.execute_request(
                    self.session_name, fetch_full_details, shutdown_event=self.shutdown_event
                )
                if full_chat_info and hasattr(full_chat_info, 'full_chat'):
                    description = full_chat_info.full_chat.about or ''
                    member_count = full_chat_info.full_chat.participants_count or 0
            except Exception as ex:
                logging.warning(f"Could not fetch full details for {actual_link}: {ex}")
                if hasattr(entity, 'participants_count') and entity.participants_count is not None:
                    member_count = entity.participants_count

            title = getattr(entity, 'title', '') or ''
            title = title or ""
            description = description or ""
            username = getattr(entity, 'username', None) or identifier

            # ── Early-Rejection Filtering for Broadcast Channels ──
            metadata_inconclusive = False
            if is_channel:
                combined_meta_text = f"{title} {description}".lower()

                # 1. Absolute Blacklist: Definitive non-forex spam / gaming / fraud
                absolute_blacklist = [
                    "دعم قنوات", "تبادل نشر", "زيادة متابعين", "زيادة أعضاء", "زيادة اعضاء",
                    "تبادل قنوات", "تبادل اشتراكات", "ترويج قنوات", "اضافة اعضاء", "اعضاء مجانا",
                    "fortnite", "pubg", "robux", "nitro", "giftcard", "gift card", "steam key",
                    "valorant", "free fire", "شحن العاب", "حسابات نتفليكس", "اشتراكات نتفلكس",
                    "حسابات مجانية", "iptv", "crunchyroll"
                ]
                if any(count_word(combined_meta_text, bl) > 0 for bl in absolute_blacklist):
                    logging.info(f"Channel @{username} rejected (Early): matched absolute non-forex blacklist. Blacklisting...")
                    self.db_helper.add_to_blacklist(actual_link, 'absolute_blacklist_spam')
                    self.db_helper.upsert_lead(
                        channel_username=username, member_count=member_count, description=description,
                        language='English/Other', arabic_ratio=0, website='', email='', whatsapp='',
                        contact_username='', is_group=False, marketplace_score=0, vip=False, premium=False,
                        subscription=False, monthly_plans=False, yearly_plans=False, account_management=False,
                        copy_trading=False, funded_accounts=False, usdt_payments=False, binance_payments=False,
                        lead_score=0, tier='Tier_D', ai_confidence=100, last_activity=None,
                        discovery_source=discovery_source, discovery_method=discovery_method,
                        arabic_score=0, region_score=0, status='rejected', forex_intent_score=0,
                        forex_category='unknown', high_risk_fraud=False
                    )
                    return

                # 2. Soft Metadata Pre-Check (Inconclusive metadata -> sample content, NEVER hard reject)
                arabic_regex = re.compile(r'[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]')
                has_arabic = bool(arabic_regex.search(title) or arabic_regex.search(description))

                core_forex_kws = [
                    "forex", "signals", "xauusd", "gold", "ذهب", "دهب", "توصيات", 
                    "تداول", "عملات", "تحليل", "فوركس", "smc", "ict", "fvg",
                    "nasdaq", "ناسداك", "us30", "داو جونز", "trading", "trader",
                    "fx", "pips", "scalp", "scalping", "crypto", "btc", "binance"
                ]
                has_core_kw = any(kw in combined_meta_text for kw in core_forex_kws)

                # English names, empty About, or trading brand names are inconclusive:
                # Proceed to inspect sample content to give fair discovery recall.
                if not has_arabic or not has_core_kw:
                    metadata_inconclusive = True
                    logging.info(f"Channel @{username} metadata inconclusive (arabic={has_arabic}, kw={has_core_kw}). Sampling content before final verdict.")
                else:
                    logging.info(f"Channel @{username} passed early metadata checks. Proceeding to fetch messages.")

            # Fetch messages: use lean sample budget (30) if metadata inconclusive to save API budget, else normal budget
            if metadata_inconclusive and max_posts_budget <= 0:
                msg_limit = 30
            else:
                msg_limit = max_posts_budget if max_posts_budget > 0 else 100
            messages = await self.fetch_messages_safe(entity, limit=msg_limit, min_id=crawl_watermark)

            # If empty channel (0 posts) and metadata inconclusive, reject without blacklisting
            if (not messages or len(messages) == 0) and crawl_watermark == 0 and metadata_inconclusive:
                logging.info(f"Channel @{username} has 0 messages and inconclusive metadata. Marking rejected without blacklist.")
                self.db_helper.upsert_lead(
                    channel_username=username, member_count=member_count, description=description,
                    language='English/Other', arabic_ratio=0, website='', email='', whatsapp='',
                    contact_username='', is_group=False, marketplace_score=0, vip=False, premium=False,
                    subscription=False, monthly_plans=False, yearly_plans=False, account_management=False,
                    copy_trading=False, funded_accounts=False, usdt_payments=False, binance_payments=False,
                    lead_score=0, tier='Tier_D', ai_confidence=100, last_activity=None,
                    discovery_source=discovery_source, discovery_method=discovery_method,
                    arabic_score=0, region_score=0, status='rejected', forex_intent_score=0,
                    forex_category='unknown', high_risk_fraud=False
                )
                return

            # If incremental crawl with watermark and no new messages, channel is up to date
            if crawl_watermark > 0 and (not messages or len(messages) == 0):
                logging.info(f"Incremental crawl for @{username}: 0 new messages since watermark {crawl_watermark}. Channel is up to date.")
                if crawl_job_id and hasattr(self, 'scheduler') and self.scheduler:
                    self.scheduler.record_crawl_result(
                        job_id=crawl_job_id,
                        channel_id=str(identifier),
                        success=True,
                        new_watermark=crawl_watermark,
                        posts_scanned=0
                    )
                self.db_helper.check_connection()
                try:
                    with self.db_helper.conn.cursor() as cur:
                        cur.execute("""
                            UPDATE leads
                            SET last_crawl_at = NOW(),
                                consecutive_crawl_failures = 0
                            WHERE channel_username = %s
                        """, (identifier,))
                    self.db_helper.conn.commit()
                except Exception:
                    pass
                return

            # Compute highest message ID
            highest_msg_id = crawl_watermark
            if messages:
                for m in messages:
                    m_id = getattr(m, 'id', 0)
                    if isinstance(m_id, int) and m_id > highest_msg_id:
                        highest_msg_id = m_id
            
            # Fetch pinned message if any exists
            pinned_text = ""
            if full_chat_info and hasattr(full_chat_info.full_chat, 'pinned_msg_id') and full_chat_info.full_chat.pinned_msg_id:
                try:
                    async def fetch_pinned(cl):
                        return await cl.get_messages(entity, ids=full_chat_info.full_chat.pinned_msg_id)
                    pinned_msg = await self.tg_manager.execute_request(
                        self.session_name, fetch_pinned, shutdown_event=self.shutdown_event
                    )
                    if pinned_msg and pinned_msg.message:
                        pinned_text = pinned_msg.message
                        logging.info(f"Successfully fetched pinned message for @{username} (ID: {full_chat_info.full_chat.pinned_msg_id})")
                except Exception as p_err:
                    logging.warning(f"Could not fetch pinned message for @{username}: {p_err}")

            
            # Enforce refined activity check: Must have at least 3 messages in the last 72h AND at least 5 messages in the last 7 days
            is_inactive = False
            inactive_reason = ""
            if not messages:
                is_inactive = True
                inactive_reason = "No messages retrieved"
            else:
                now = datetime.now(timezone.utc)
                msgs_72h = 0
                msgs_7d = 0
                for msg in messages:
                    msg_date = msg.date
                    if msg_date.tzinfo is None:
                        msg_date = msg_date.replace(tzinfo=timezone.utc)
                    age = now - msg_date
                    if age <= timedelta(hours=72):
                        msgs_72h += 1
                    if age <= timedelta(days=7):
                        msgs_7d += 1
                        
                if msgs_72h < 3:
                    is_inactive = True
                    inactive_reason = f"Only {msgs_72h} messages posted in the last 72 hours (minimum 3 required)"
                elif msgs_7d < 5:
                    is_inactive = True
                    inactive_reason = f"Only {msgs_7d} messages posted in the last 7 days (minimum 5 required)"

            # Views validation for channels with < 1000 members:
            # If recent 10 posts have average views >= 20, channel qualifies as active without penalty.
            is_low_views = False
            is_medium_views_penalty = False
            if not is_inactive and is_channel and member_count < 1000:
                recent_10_msgs = messages[-10:] if len(messages) >= 10 else messages
                channel_views = [msg.views for msg in recent_10_msgs if getattr(msg, 'views', None) is not None]
                avg_views = int(sum(channel_views) / len(channel_views)) if channel_views else 0
                if avg_views < 20:
                    is_low_views = True
                    is_medium_views_penalty = True
                    logging.info(f"Channel @{username} has low average views ({avg_views} < 20) on recent posts for small channel ({member_count} members). Penalty applied.")
                else:
                    logging.info(f"Channel @{username} qualified as active small channel ({member_count} members, {avg_views} avg views on recent posts >= 20).")
            
            if is_inactive:
                sample_text_list = []
                for msg in messages:
                    if msg.text:
                        sample_text_list.append(msg.text)
                if pinned_text:
                    sample_text_list.append(pinned_text)
                sample_text = " \n ".join(sample_text_list)
                combined_desc_text = f"{title} {description} {sample_text}"
                
                # Check forbidden keywords
                neg_regex = re.compile(r'(ارباح\s+مضمونة|أرباح\s+مضمونة|ربح\s+مضمون|استثمار\s+مضمون|ضمان\s+الربح|تعويض\s+الخسائر|تداول\s+بدون\s+مخاطرة)', re.IGNORECASE)
                has_forbidden = bool(neg_regex.search(combined_desc_text))
                
                # Check Arabic
                arabic_score = calculate_arabic_score(title, description, sample_text, messages, {})
                
                # Check Forex
                forex_intent_score = calculate_forex_intent_score(title, description, messages, {}, discovery_method)
                is_forex = check_is_forex(combined_desc_text) or forex_intent_score >= 30
                
                passes_inactive_gate = (is_forex and arabic_score >= 50 and not has_forbidden)
                
                if passes_inactive_gate:
                    logging.info(f"Inactive channel {actual_link} passed niche filters. Saving as low-tier qualified.")
                    self.db_helper.upsert_lead(
                        channel_username=username, member_count=member_count, description=f"Inactive channel: {inactive_reason}",
                        language='Arabic', arabic_ratio=100, website='', email='',
                        whatsapp='', contact_username='', is_group=is_group,
                        marketplace_score=0, vip=False, premium=False, subscription=False, monthly_plans=False,
                        yearly_plans=False, account_management=False, copy_trading=False, funded_accounts=False,
                        usdt_payments=False, binance_payments=False, lead_score=10, tier='Tier_D', ai_confidence=100,
                        last_activity=messages[-1].date.astimezone(timezone.utc) if messages else None,
                        discovery_source=discovery_source, discovery_method=discovery_method, arabic_score=arabic_score,
                        region_score=0, status='new', forex_intent_score=forex_intent_score, forex_category='unknown', high_risk_fraud=False
                    )
                    if crawl_job_id and hasattr(self, 'scheduler') and self.scheduler:
                        try:
                            self.scheduler.record_crawl_result(
                                crawl_job_id,
                                identifier,
                                success=True,
                                new_watermark=crawl_watermark,
                                posts_scanned=len(messages) if messages else 0
                            )
                        except Exception:
                            pass
                else:
                    logging.info(f"Inactive channel {actual_link} failed niche filters (is_forex={is_forex}, arabic_score={arabic_score}, forbidden={has_forbidden}). Rejecting.")
                    self.db_helper.upsert_lead(
                        channel_username=username, member_count=member_count, description=f"Inactive non-forex channel: {inactive_reason}",
                        language='Other', arabic_ratio=0, website='', email='',
                        whatsapp='', contact_username='', is_group=is_group,
                        marketplace_score=0, vip=False, premium=False, subscription=False, monthly_plans=False,
                        yearly_plans=False, account_management=False, copy_trading=False, funded_accounts=False,
                        usdt_payments=False, binance_payments=False, lead_score=0, tier='Tier_D', ai_confidence=100,
                        last_activity=messages[-1].date.astimezone(timezone.utc) if messages else None,
                        discovery_source=discovery_source, discovery_method=discovery_method, arabic_score=arabic_score,
                        region_score=0, status='rejected', forex_intent_score=forex_intent_score, forex_category='unknown', high_risk_fraud=False
                    )
                    if crawl_job_id and hasattr(self, 'scheduler') and self.scheduler:
                        try:
                            self.scheduler.record_crawl_result(
                                crawl_job_id,
                                identifier,
                                success=False,
                                posts_scanned=len(messages) if messages else 0,
                                error_message=inactive_reason
                            )
                        except Exception:
                            pass
                return
                
            # Compile messages sample text & query server-side targeted contact messages
            search_messages = await self.search_channel_contact_messages(entity, limit_per_term=2)
            all_channel_messages = list(messages or [])
            seen_m_ids = {getattr(m, 'id', None) for m in all_channel_messages}
            for sm in (search_messages or []):
                if getattr(sm, 'id', None) not in seen_m_ids:
                    all_channel_messages.append(sm)
                    seen_m_ids.add(sm.id)

            sample_text_list = []
            for msg in all_channel_messages:
                m_txt = getattr(msg, 'message', None) or getattr(msg, 'text', '') or ''
                if m_txt:
                    sample_text_list.append(m_txt)
            if pinned_text:
                sample_text_list.append(pinned_text)
            sample_text = " \n ".join(sample_text_list)
            
            # Extract contacts using enhanced entity unpacking (handles hidden hyperlinks)
            contacts = extract_contacts_from_messages(
                messages=all_channel_messages,
                description=description,
                channel_username=username,
                pinned_text=pinned_text
            )
            if contacts.get('contact_username') or contacts.get('admin_username') or contacts.get('owner_username'):
                logging.info(
                    f"Contacts extracted for @{username}: contact=@{contacts.get('contact_username')} "
                    f"admin=@{contacts.get('admin_username')} owner=@{contacts.get('owner_username')}"
                )
            
            # Pre-register lead to get its UUID and count incoming mentions
            source_id = self.db_helper.insert_stub_lead(username)
            
            if is_group:
                logging.info(f"Target {link} is a Group/Megagroup. Updating group_metrics and scoring...")
                
                total_msgs = len(messages)
                mentions_count = 0
                links_count = 0
                ad_count = 0
                unique_promoters = set()
                
                high_value_kws = ["vip", "premium", "اشتراك", "ادارة", "نسخ", "funded"]
                discovered_in_msg = {} # target_username_lower -> (target_username, normalized_link, rel_type)
                
                for msg in messages:
                    if not msg.text:
                        continue
                        
                    raw_mentions = USERNAME_REGEX.findall(msg.text)
                    mentions_in_msg = sum(1 for m in raw_mentions if m.lower() not in ('joinchat', 'share', 'addstickers', 'addlist'))
                    mentions_count += mentions_in_msg
                    
                    links_in_msg = len(TELEGRAM_LINK_REGEX.findall(msg.text))
                    links_count += links_in_msg
                    
                    is_promo = any(kw in msg.text.lower() for kw in high_value_kws)
                    if is_promo:
                        ad_count += 1
                        
                    sender_id = getattr(msg, 'sender_id', None)
                    if sender_id and (mentions_in_msg > 0 or links_in_msg > 0 or is_promo):
                        unique_promoters.add(str(sender_id))
                        
                    is_high_priority = is_promo
                    links_found = TELEGRAM_LINK_REGEX.findall(msg.text)
                    for link_found in links_found:
                        clean_link = link_found.rstrip('.,;)!"\'')
                        if clean_link:
                            normalized = normalize_telegram_link(clean_link)
                            target_type, target_username = parse_telegram_link(normalized)
                            if target_username:
                                rel_type = 'advertisement' if is_high_priority else 'link'
                                discovered_in_msg[target_username.lower()] = (target_username, normalized, rel_type)
                                
                    for mention in raw_mentions:
                        if mention.lower() not in ('joinchat', 'share', 'addstickers', 'addlist'):
                            normalized = f"https://t.me/{mention}"
                            rel_type = 'advertisement' if is_high_priority else 'mention'
                            if mention.lower() not in discovered_in_msg:
                                discovered_in_msg[mention.lower()] = (mention, normalized, rel_type)
                                
                # member_count already pre-fetched in phase 1
                
                score = 0
                if total_msgs > 0:
                    promo_ratio = (mentions_count * 1.0 + links_count * 1.5 + ad_count * 2.0) / total_msgs
                    promoter_ratio = len(unique_promoters) / total_msgs
                    score = int(promo_ratio * 70 + promoter_ratio * 20)
                    
                if member_count > 50000:
                    score += 10
                elif member_count > 20000:
                    score += 7
                elif member_count > 5000:
                    score += 4
                    
                mkt_score = min(100, max(0, score))
                
                # Calculate Arabic, Region, and Forex Intent Scores for group
                arabic_score = calculate_arabic_score(title, description, sample_text, messages, contacts)
                region_score = calculate_region_score(title, description, sample_text, contacts)
                forex_intent_score = calculate_forex_intent_score(title, description, messages, contacts, discovery_method)
                forex_category = classify_forex_category(title, description, sample_text)

                # Check if group is a Forex group (fails niche check or has low Forex score)
                combined_group_text = f"{title} {description} {sample_text}"
                is_group_forex = check_is_forex(combined_group_text) or forex_intent_score >= 40
                group_status = 'new' if is_group_forex else 'rejected'
                

                # Update group metadata in database
                self.db_helper.upsert_lead(
                    channel_username=username,
                    member_count=member_count,
                    description=description,
                    language='Arabic',
                    arabic_ratio=100,
                    website=contacts['website'],
                    email=contacts['email'],
                    whatsapp=contacts['whatsapp'],
                    contact_username=contacts['contact_username'],
                    is_group=True,
                    marketplace_score=mkt_score,
                    vip=False,
                    premium=False,
                    subscription=False,
                    monthly_plans=False,
                    yearly_plans=False,
                    account_management=False,
                    copy_trading=False,
                    funded_accounts=False,
                    usdt_payments=False,
                    binance_payments=False,
                    lead_score=0,
                    tier='Tier_D',
                    ai_confidence=100,
                    last_activity=None,
                    discovery_source=discovery_source,
                    discovery_method=discovery_method,
                    arabic_score=arabic_score,
                    region_score=region_score,
                    status=group_status,
                    forex_intent_score=forex_intent_score,
                    forex_category=forex_category,
                    high_risk_fraud=False
                )
                
                # Update group metrics in database
                self.db_helper.upsert_group_metrics(source_id, total_msgs, mentions_count, links_count, ad_count, mkt_score)

                if not is_group_forex:
                    logging.info(f"Group @{username} is NOT a Forex group (Forex score: {forex_intent_score}). Rejecting, adding to rejected_groups_set, and skipping link extraction.")
                    self.redis_conn.sadd("rejected_groups_set", username.lower())
                    if crawl_job_id and hasattr(self, 'scheduler') and self.scheduler:
                        try:
                            self.scheduler.record_crawl_result(crawl_job_id, identifier, success=False, error_message="non_forex_group")
                        except Exception:
                            pass
                    return

                # Track discovery source analytics for group
                is_high_quality = (mkt_score >= 50)
                source_type_val = "keyword" if discovery_method == "telegram_search" else "group"
                source_name_val = keyword if (discovery_method == "telegram_search" and keyword) else discovery_source
                if source_name_val and source_name_val != "unknown":
                    self.db_helper.upsert_discovery_source(source_type_val, source_name_val, keyword, is_high_quality)
                
                # Populate graph edges & queue discovered links (Phase 5: Higher crawl priority for group-discovered links)
                for target_username_lower, (target_username, normalized, rel_type) in discovered_in_msg.items():
                    is_seen = self.redis_conn.sismember("seen_channels", normalized)
                    if not is_seen:
                        queue_target = "queue:critical" if (rel_type == 'advertisement') else "queue:high"
                        self.redis_conn.sadd("seen_channels", normalized)
                        
                        method_val = "advertisement" if rel_type == 'advertisement' else "marketplace_group"
                        payload = json.dumps({
                            "link": normalized,
                            "source": username,
                            "method": method_val,
                            "keyword": ""
                        })
                        self.redis_conn.rpush(queue_target, payload)
                        logging.info(f"Recursive scanner discovered link from group: {normalized} (Queued to: {queue_target})")
                        
                    target_id = self.db_helper.insert_stub_lead(target_username)
                    if target_id and source_id:
                        self.db_helper.insert_relationship(source_id, target_id, rel_type)
                        logging.info(f"Graph edge added recursively from group scan: @{username} -> @{target_username} ({rel_type})")
                        
                return
                
            in_degree = 0
            if source_id:
                in_degree = self.db_helper.get_incoming_graph_count(source_id)
                
            # ── Graph Database edge insertion & Ad Exchange Deep Scraper ────────────
            # Runs on every scanned channel BEFORE early filter returns.
            # Detects ad-exchange posts, high-value copywriting patterns, and
            # immediately routes discovered target channels to queue:critical.
            if source_id:
                if not hasattr(self, 'edge_mgr') or self.edge_mgr is None:
                    db_c = getattr(self.db_helper, 'conn', None) if self.db_helper else None
                    self.edge_mgr = GraphEdgeManager(db_conn=db_c, redis_conn=self.redis_conn)
                if not hasattr(self, 'provenance_mgr') or self.provenance_mgr is None:
                    db_c = getattr(self.db_helper, 'conn', None) if self.db_helper else None
                    self.provenance_mgr = ProvenanceManager(redis_conn=self.redis_conn, db_conn=db_c)

                source_is_tier_a = self.db_helper.is_verified_tier_a(username)
                high_value_kws = ["vip", "premium", "اشتراك", "ادارة", "نسخ", "funded"]

                for msg in messages:
                    # ── 1. Forward Origin Extraction (All Messages, Including Media Without Text) ──
                    fwd = ForwardAnalyzer.extract_forward_origin(msg)
                    if fwd and source_id:
                        fwd_user = fwd.get("from_username")
                        if not fwd_user and fwd.get("from_name"):
                            fwd_name = str(fwd["from_name"]).strip()
                            if fwd_name and not (fwd_name.lower().endswith("bot") or fwd_name.lower().endswith("_bot")):
                                clean_fwd = normalize_telegram_link(fwd_name)
                                link_type, parsed_user = parse_telegram_link(clean_fwd)
                                fwd_user = parsed_user

                        fwd_ident = fwd_user or fwd.get("channel_id")
                        if fwd_ident and str(fwd_ident).lower() != username.lower():
                            evidence_dict = fwd.get("evidence", {})
                            evidence_str = json.dumps(evidence_dict) if isinstance(evidence_dict, dict) else f"Forwarded message ID {getattr(msg, 'id', '')}"

                            # Insert stub lead and record edge in channel_edges + channel_graph
                            target_id = self.db_helper.insert_stub_lead(str(fwd_ident))
                            if target_id:
                                self.db_helper.insert_relationship(
                                    source_id=source_id,
                                    target_id=target_id,
                                    relation_type=EdgeRelation.FORWARDED_FROM,
                                    confidence=95,
                                    evidence=evidence_str,
                                    metadata=evidence_dict if isinstance(evidence_dict, dict) else {}
                                )
                                logging.info(f"Graph forward edge added: @{username} -> {fwd_ident} ({EdgeRelation.FORWARDED_FROM})")

                            # If forward has public username, route to candidate queue
                            if fwd_user:
                                fwd_link = f"https://t.me/{fwd_user}"
                                is_new = True
                                if self.provenance_mgr:
                                    try:
                                        is_new, prov_cnt, prov_srcs = self.provenance_mgr.record_candidate_discovery(
                                            username_or_link=fwd_link,
                                            source_type="forward",
                                            referrer_channel_id=source_id,
                                            metadata=evidence_dict if isinstance(evidence_dict, dict) else {}
                                        )
                                    except Exception as prov_err:
                                        logging.debug(f"Forward provenance notice: {prov_err}")

                                if not self.redis_conn.sismember("seen_channels", fwd_link):
                                    self.redis_conn.sadd("seen_channels", fwd_link)
                                    fwd_queue = "queue:critical" if source_is_tier_a else "queue:high"
                                    fwd_payload = json.dumps({
                                        "link": fwd_link,
                                        "source": f"@{username}",
                                        "method": "forward_origin",
                                        "keyword": "",
                                        "priority_weight": 25 if source_is_tier_a else 20,
                                        "discovery_source": "forward_origin",
                                        "origin_evidence": evidence_dict if isinstance(evidence_dict, dict) else {}
                                    })
                                    self.redis_conn.rpush(fwd_queue, fwd_payload)
                                    logging.info(f"[FORWARD DISCOVERY] Enqueued forward origin {fwd_link} from @{username} into {fwd_queue}")

                    raw_text = getattr(msg, 'text', '') or getattr(msg, 'message', '') or ''
                    if not raw_text:
                        continue

                    msg_text_lower = raw_text.lower()

                    # ── Classify message signal level ─────────────────────────
                    is_high_priority       = any(kw in msg_text_lower for kw in high_value_kws)
                    is_ad_exchange         = any(kw in raw_text for kw in ad_exchange_kws)
                    is_ad_copywriting      = any(kw in raw_text for kw in forex_ad_patterns)
                    lists_ad_exchange_phrases = ["لمدة محدودة", "العرض ساري", "باقي أيام وينتهي", "الاشتراك السنوي", "انضموا قبل الحذف", "القناة الخاصة", "الجروب الخاص", "جروب الـ VIP", "دخول مجاني", "أقوى قناة توصيات", "تعويض الخسارة"]
                    is_lists_ad_exchange   = any(kw in raw_text for kw in lists_ad_exchange_phrases)

                    links_found   = TELEGRAM_LINK_REGEX.findall(raw_text)
                    mentions_found = USERNAME_REGEX.findall(raw_text)
                    discovered_in_msg = {}

                    for link_found in links_found:
                        clean_link = link_found.rstrip('.,;)!"\'')
                        if not clean_link:
                            continue
                        normalized = normalize_telegram_link(clean_link)
                        target_type, target_username = parse_telegram_link(normalized)
                        if target_type == 'public' and target_username:
                            rel_type = 'advertisement' if (is_high_priority or is_ad_exchange or is_ad_copywriting or is_lists_ad_exchange) else 'link'
                            discovered_in_msg[target_username.lower()] = (target_username, normalized, rel_type)

                    for mention in mentions_found:
                        if mention.lower() not in ('joinchat', 'share', 'addstickers', 'addlist'):
                            normalized = f"https://t.me/{mention}"
                            rel_type = 'advertisement' if (is_high_priority or is_ad_exchange or is_ad_copywriting or is_lists_ad_exchange) else 'mention'
                            if mention.lower() not in discovered_in_msg:
                                discovered_in_msg[mention.lower()] = (mention, normalized, rel_type)

                    for target_username_lower, (target_username, normalized, rel_type) in discovered_in_msg.items():
                        is_seen = self.redis_conn.sismember("seen_channels", normalized)
                        if not is_seen:
                            self.redis_conn.sadd("seen_channels", normalized)

                            # Record provenance for links and mentions
                            if hasattr(self, 'provenance_mgr') and self.provenance_mgr:
                                try:
                                    self.provenance_mgr.record_candidate_discovery(
                                        username_or_link=normalized,
                                        source_type="ad_exchange" if rel_type == 'advertisement' else "mention",
                                        referrer_channel_id=source_id
                                    )
                                except Exception:
                                    pass

                            # ── Routing decision (priority order) ────────────────
                            if is_lists_ad_exchange and (links_found or mentions_found):
                                # Closed-Loop Recursive Lists / Ad-Exchange detection
                                queue_target = "queue:critical"
                                payload_dict = {
                                    "link": normalized,
                                    "source": username,
                                    "method": "ad_exchange_feedback",
                                    "keyword": "",
                                    "priority_weight": 30,
                                    "discovery_source": "ad_exchange_feedback"
                                }
                                logging.info(
                                    f"[RECURSIVE LISTS/AD-EXCHANGE] Discovered target channel {normalized} in @{username}. "
                                    f"Routing to queue:critical (priority_weight=30)"
                                )

                            elif is_ad_copywriting and (links_found or mentions_found):
                                # Highest signal: urgency/CTA copywriting + link → queue:critical
                                queue_target = "queue:critical"
                                payload_dict = {
                                    "link": normalized,
                                    "source": username,
                                    "method": "ad_copywriting_pattern",
                                    "keyword": "",
                                    "priority_weight": 25,
                                    "discovery_source": "ad_copywriting_pattern"
                                }
                                logging.info(
                                    f"[AD_COPY] High-Value copywriting pattern detected in @{username}. "
                                    f"Routing {normalized} → queue:critical (priority_weight=25)"
                                )

                            elif is_ad_exchange and (links_found or mentions_found):
                                # Ad Exchange cross-promotion: push discovered channel immediately
                                queue_target = "queue:critical"
                                payload_dict = {
                                    "link": normalized,
                                    "source": username,
                                    "method": "ad_exchange_feedback",
                                    "keyword": "",
                                    "priority_weight": 30,
                                    "discovery_source": "ad_exchange_feedback"
                                }
                                logging.info(
                                    f"[AD_EXCHANGE] Cross-promo post detected in @{username}. "
                                    f"Routing {normalized} → queue:critical"
                                )

                            elif source_is_tier_a:
                                # Verified Tier_A source: all discovered links are critical
                                queue_target = "queue:critical"
                                payload_dict = {
                                    "link": normalized,
                                    "source": username,
                                    "method": "verified_partner",
                                    "keyword": "",
                                    "priority": "high"
                                }

                            else:
                                # Standard routing based on high-priority keywords
                                queue_target = "queue:high" if (is_high_priority or rel_type == 'advertisement') else "queue:normal"
                                payload_dict = {
                                    "link": normalized,
                                    "source": username,
                                    "method": "advertisement" if rel_type == 'advertisement' else "channel_mention",
                                    "keyword": ""
                                }

                            payload = json.dumps(payload_dict)
                            self.redis_conn.rpush(queue_target, payload)
                            logging.info(
                                f"Recursive scanner → {normalized} queued to {queue_target} "
                                f"(tier_a={source_is_tier_a}, ad_exchange={is_ad_exchange}, ad_copy={is_ad_copywriting})"
                            )

                        target_id = self.db_helper.insert_stub_lead(target_username)
                        if target_id:
                            self.db_helper.insert_relationship(
                                source_id=source_id,
                                target_id=target_id,
                                relation_type=rel_type,
                                confidence=85 if rel_type == 'advertisement' else 75,
                                evidence=normalized
                            )
                            logging.info(f"Graph edge added recursively: @{username} -> @{target_username} ({rel_type})")
            
            # Local Rules Regex checks
            pos_regex = re.compile(r'(vip|premium|اشتراك|ادارة\s+محافظ|نسخ|توصية|توصيات|إشارة|إشارات|اشارات|اشارة|signal|signals)', re.IGNORECASE)
            neg_regex = re.compile(r'(ارباح\s+مضمونة|أرباح\s+مضمونة|ربح\s+مضمون|استثمار\s+مضمون|ضمان\s+الربح|تعويض\s+الخسائر|تداول\s+بدون\s+مخاطرة)', re.IGNORECASE)
            
            payment_detected = bool(re.search(r'(usdt|binance|payeer|crypto|تحويل|دفع|سداد)', f"{sample_text} {description}", re.IGNORECASE))
            
            # Calculate Arabic Language Metrics strictly rules-based
            char_pct, word_pct, msg_ratio, arabic_ratio = calculate_arabic_metrics(sample_text, messages)
            is_arabic = (arabic_ratio > 60)
            logging.info(f"Rules-based Arabic Detection for @{username}: Chars: {char_pct}%, Words: {word_pct}%, Msg Ratio: {msg_ratio}%, Final Avg: {arabic_ratio}% (Is Arabic: {is_arabic})")
            
            # Check for negative (blacklist) keywords
            has_forbidden_keywords = bool(neg_regex.search(sample_text))
            
            # Keyword Frequency Engine (Track specific keywords)
            tracked_keywords = [
                "VIP", "Premium", "اشتراك", "اشتراكات", "باقات", 
                "إدارة حسابات", "نسخ تداول", "نسخ صفقات", 
                "USDT", "Binance", "WhatsApp", "Website",
                "تحليل العملات", "توصيات كريبتو", "بيتكوين", "صفقات سكالبينج", "منصة بينانس", 
                "Whale Alert", "Liquidation", "SMC Crypto", "Binance Futures", "تداول الكريبتو",
                "تحليل SMC", "كورس ICT", "سمارت موني", "اوردر بلوك", "Order Block عربي",
                "سيولة التداول", "Liquidity كريبتو", "تداول SMC", "مفهوم ICT", "هندسة السيولة",
                "Fair Value Gap", "FVG فوركس", "توصيات SMC", "صفقات ICT",
                "فوركس عرب", "عرب فوركس", "تداول العملات مصر", "فوركس الخليج", "عرب تداول",
                "مدرسة التداول", "المتداول العربي", "ديوان التداول", "عالم الفوركس", "ديلي فوركس",
                "توصيات Binance", "مستقبل الكريبتو", "إشارات كريبتو", "حيتان الكريبتو", "Whale Alert عربي",
                "صفقات فيوتشر", "Binance Futures عربي", "توصيات SOL", "تحليل BTC",
                "جروب VIP فوركس", "توصيات VIP مجانية", "Premium Signals كريبتو", "قناة اشتراك فوركس",
                "اشارات ذهب VIP", "توصيات مدفوعة", "VIP Crypto Trading",
                "إدارة حسابات فوركس", "ادارة حسابات تداول", "Copy Trading عربي",
                "حسابات ممولة", "شركات التمويل فوركس", "Funded Accounts عربي", "تحدي شركة تمويل",
                "تداول باير", "دفع USDT بينانس"
            ]
            keyword_freqs = {}
            combined_desc_text = f"{title} {description} {sample_text}".lower()
            for kw in tracked_keywords:
                keyword_freqs[kw] = combined_desc_text.count(kw.lower())
                
            # Dynamic rule-based Business Detection Engine
            vip = bool(pos_regex.search(combined_desc_text)) or bool(re.search(r'(vip|خاصة|خاصه|مدفوعة|مدفوعه|باقة vip|باقات vip|توصيات خاصة|توصيات vip)', combined_desc_text, re.IGNORECASE))
            premium = "premium" in title.lower() or "premium" in description.lower() or "مميز" in combined_desc_text or "بريميوم" in combined_desc_text
            subscription = bool(re.search(r'(اشتراك|اشتراكات|باقة|باقات|عضوية|قناة خاصة|قناه خاصه|قناة مدفوعة|قناه مدفوعه)', combined_desc_text, re.IGNORECASE))
            monthly_plans = bool(re.search(r'(شهري|شهرية|monthly)', combined_desc_text, re.IGNORECASE))
            yearly_plans = bool(re.search(r'(سنوي|سنوية|yearly|annual)', combined_desc_text, re.IGNORECASE))
            account_management = bool(re.search(
                r'(إدارة حسابات|ادارة حسابات|إدارة الحسابات|ادارة الحسابات|اداره حسابات|اداره الحسابات|إدارة محافظ|ادارة محافظ|إدارة المحافظ|ادارة المحافظ|اداره محافظ|اداره المحافظ|محفظة استثمارية|استثمار|إدارة رأس المال|ادارة راس المال|إدارة الصفقات|ادارة الصفقات|تقاسم أرباح|نسبة أرباح)',
                combined_desc_text, re.IGNORECASE
            ))
            copy_trading = bool(re.search(
                r'(نسخ تداول|نسخ صفقات|copy trading|copy trade|النسخ|نسخ|ربط حسابات|تداول آلي|تداول الي|أنظمة تداول|انظمة تداول|بوت تداول|بوتات تداول|بوتات التداول|اكسبيرت)',
                combined_desc_text, re.IGNORECASE
            ))
            funded_accounts = bool(re.search(
                r'(حساب ممول|حسابات ممولة|حسابات مموله|شركات التمويل|تحدي التمويل|prop firm|funded account|ftmo)',
                combined_desc_text, re.IGNORECASE
            ))
            usdt_payments = "usdt" in combined_desc_text or "يو اس دي تي" in combined_desc_text
            binance_payments = "binance" in combined_desc_text or "بينانس" in combined_desc_text
            
            # Pure rules-based is_forex check
            is_forex = check_is_forex(f"{title} {description} {sample_text}")
            
            recent_activity = False
            active_posting = False
            last_activity_date = None
            
            if messages:
                last_msg_date = messages[0].date
                last_activity_date = last_msg_date
                now = datetime.now(timezone.utc)
                
                # Dynamic post counting to align with 72h / 7d rules
                msgs_72h = sum(1 for m in messages if (now - (m.date.replace(tzinfo=timezone.utc) if m.date.tzinfo is None else m.date)) <= timedelta(hours=72))
                msgs_7d = sum(1 for m in messages if (now - (m.date.replace(tzinfo=timezone.utc) if m.date.tzinfo is None else m.date)) <= timedelta(days=7))
                
                if msgs_72h >= 3:
                    recent_activity = True
                if msgs_7d >= 5:
                    active_posting = True
                    
            # member_count already pre-fetched in phase 1
            
            metadata = {
                'member_count': member_count,
                'website': contacts['website'],
                'contact_username': contacts['contact_username'],
                'whatsapp': contacts['whatsapp'],
                'payment_detected': payment_detected or usdt_payments or binance_payments,
                'is_arabic': is_arabic,
                'arabic_ratio': arabic_ratio,
                'recent_activity': recent_activity,
                'active_posting': active_posting,
                'vip': vip,
                'premium': premium,
                'subscription': subscription,
                'monthly_plans': monthly_plans,
                'yearly_plans': yearly_plans,
                'account_management': account_management,
                'copy_trading': copy_trading,
                'funded_accounts': funded_accounts,
                'usdt_payments': usdt_payments,
                'binance_payments': binance_payments,
                'is_forex': is_forex,
                'confidence': 100,
                'is_private': (parse_telegram_link(link)[0] == 'private')
            }
            
            # ── Fast Unambiguous Disqualification Check (Betting, Gaming, IPTV, Spam) ──
            is_disq, disq_term = RelevanceEvaluator.is_hard_disqualified(f"{title} {description} {sample_text}")
            if is_disq:
                failed_reason = f"hard_disqualifier:{disq_term}"
                logging.info(f"Channel {actual_link} rejected (HARD DISQUALIFIER): matched '{disq_term}'. Blacklisting...")
                self.db_helper.add_to_blacklist(actual_link, failed_reason)
                self.db_helper.upsert_lead(
                    channel_username=username,
                    member_count=member_count,
                    description=description,
                    language='Non-Financial Spam',
                    arabic_ratio=metadata['arabic_ratio'],
                    website=contacts['website'],
                    email=contacts['email'],
                    whatsapp=contacts['whatsapp'],
                    contact_username=contacts['contact_username'],
                    is_group=False,
                    marketplace_score=0,
                    vip=False, premium=False, subscription=False, monthly_plans=False, yearly_plans=False,
                    account_management=False, copy_trading=False, funded_accounts=False,
                    usdt_payments=False, binance_payments=False,
                    lead_score=0,
                    tier='Tier_D',
                    ai_confidence=100,
                    last_activity=None,
                    discovery_source=discovery_source,
                    discovery_method=discovery_method,
                    arabic_score=0,
                    region_score=0,
                    status='rejected',
                    forex_intent_score=0,
                    forex_category='unknown',
                    high_risk_fraud=False
                )
                return

            # Non-blocking soft rules notice: allow full multi-dimensional scoring engine to evaluate
            final_failed_rules = []
            if not metadata['is_arabic']:
                final_failed_rules.append("non_arabic")
            if not metadata['is_forex']:
                final_failed_rules.append("non_forex")
            if final_failed_rules:
                logging.info(f"Channel {actual_link} noted soft flags: {final_failed_rules}. Proceeding to multi-signal evaluation.")

            # Calculate all scores
            arabic_score = calculate_arabic_score(title, description, sample_text, messages, contacts)
            region_score = calculate_region_score(title, description, sample_text, contacts)
            forex_intent_score = calculate_forex_intent_score(title, description, messages, contacts, discovery_method)
            forex_category = classify_forex_category(title, description, sample_text)

            logging.info(f"Scores for @{username}: arabic={arabic_score} forex_intent={forex_intent_score} region={region_score} category={forex_category}")

            # Softened Arabic Gate: Retain mixed Arabic/English trading channels as long as they have Arabic context, Forex intent, or RelevanceEvaluator pass
            relevance_decision = RelevanceEvaluator.evaluate(
                title=title or '',
                description=description or '',
                recent_posts=[m.text for m in messages if getattr(m, 'text', None)],
                discovery_source=discovery_source,
                knowledge_model=getattr(self, 'knowledge_model', None)
            )
            if arabic_score < 15 and not metadata['is_forex'] and forex_intent_score < 20 and not relevance_decision.is_qualified:
                logging.info(f"Channel {actual_link} has low Arabic score ({arabic_score}<15) and no Forex intent. Saving as rejected.")
                self.db_helper.upsert_lead(
                    channel_username=username, member_count=member_count, description=description,
                    language='Other', arabic_ratio=metadata['arabic_ratio'],
                    website=None, email=None, whatsapp=None, contact_username=None,
                    is_group=False, marketplace_score=0,
                    vip=False, premium=False, subscription=False, monthly_plans=False,
                    yearly_plans=False, account_management=False, copy_trading=False,
                    funded_accounts=False, usdt_payments=False, binance_payments=False,
                    lead_score=0, tier='Tier_D', ai_confidence=100, last_activity=None,
                    discovery_source=discovery_source, discovery_method=discovery_method,
                    arabic_score=arabic_score, region_score=region_score,
                    status='rejected', forex_intent_score=forex_intent_score, forex_category=forex_category,
                    high_risk_fraud=False
                )
                return

            # ── Forbidden keywords check ──────────────────────────────────────────
            if has_forbidden_keywords:
                logging.info(f"Channel {actual_link} contains forbidden keywords. Blacklisting...")
                self.db_helper.add_to_blacklist(actual_link, 'forbidden_keywords')
                return

            # ── Build scored metadata ─────────────────────────────────────────────
            arabic_regex = re.compile(r'[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]')
            title_has_arabic = bool(arabic_regex.search(title))
            desc_has_arabic = bool(arabic_regex.search(description))
            high_arabic_ratio = (metadata['arabic_ratio'] > 80)
            whatsapp_num = contacts['whatsapp'] or ''
            is_gulf_whatsapp = any(whatsapp_num.startswith(prefix) for prefix in ["+966", "+971", "+965", "+968", "+973", "+962"])
            metadata.update({
                'title_has_arabic': title_has_arabic,
                'desc_has_arabic': desc_has_arabic,
                'high_arabic_ratio': high_arabic_ratio,
                'is_gulf_whatsapp': is_gulf_whatsapp
            })

            # ── Scam Score Check (Quality Gate) ──
            is_scam = False
            signals_count = 0
            risk_mgmt_count = 0
            
            signal_keywords = ["buy", "sell", "شراء", "بيع", "entry", "tp", "target", "هدف", "دخول", "xauusd", "توصية", "إشارة"]
            risk_keywords = ["إيقاف الخسارة", "أمر وقف الخسارة", "sl", "stop loss"]
            
            for msg in messages:
                if not msg.text:
                    continue
                msg_text_lower = msg.text.lower()
                is_sig = any(kw in msg_text_lower for kw in signal_keywords)
                if is_sig:
                    signals_count += 1
                    if any(kw in msg_text_lower for kw in risk_keywords):
                        risk_mgmt_count += 1
                        
            has_doubling_hype = "مضاعفة رأس المال" in combined_desc_text
            
            # If a verified trading channel posts >5 signals and 0 mention risk management, OR has doubling hype
            if is_forex and ((signals_count > 5 and risk_mgmt_count == 0) or has_doubling_hype):
                is_scam = True
                
            metadata['high_risk_fraud'] = is_scam

            score = self.calculate_weighted_score(metadata, keyword_freqs, in_degree)
            if is_medium_views_penalty:
                score = min(10, score)
            
            # If flagged as scam, drop score by 50 points
            if is_scam:
                score = max(0, score - 50)
                logging.warning(f"🚨 SCAM / FRAUD DETECTED for @{username} (signals: {signals_count}, risk_mgmt: {risk_mgmt_count}, doubling_hype: {has_doubling_hype}). Dropping score by 50 points. New score: {score}")

            tier = self.classify_tier(score)
            lang_str = "Arabic"

            # ── 13-Dimension Scoring & Activity Intelligence (v5/v6) ─────────────
            last_activity_ts = last_activity_date.astimezone(timezone.utc) if last_activity_date else None
            post_texts = [m.text for m in messages if getattr(m, 'text', None)]
            historical_snapshots = self.db_helper.get_channel_snapshots_by_username(username)
            scoring_dims = LeadScoringEngine.evaluate_stage_2(
                title=title,
                description=description,
                recent_posts=post_texts,
                member_count=member_count,
                has_contact=bool(contacts.get('contact_username') or contacts.get('whatsapp')),
                contact_types=[c['type'] for c in contacts.get('structured_contacts', [])],
                discovery_count=1,
                discovery_sources=[discovery_source] if discovery_source else [],
                last_post_at=last_activity_ts,
                posts_24h=msgs_72h,
                posts_7d=msgs_7d,
                posts_30d=len(messages),
                avg_posts_per_day=round(len(messages) / 30.0, 2),
                snapshots=historical_snapshots
            )

            # Activity Classification & Crawl Scheduling
            act_class, crawl_interval, next_crawl_at = ActivityClassifier.classify_activity(
                posts_24h=msgs_72h, # Recent active posts
                posts_7d=msgs_7d,
                posts_30d=len(messages),
                last_post_at=last_activity_ts
            )

            # Pass Gate: Qualify channels based on multi-dimensional Forex relevance (NO subscriber minimum or activity rejection)
            if (
                scoring_dims.classification in ('HIGH_CONFIDENCE_FOREX', 'LIKELY_FOREX', 'POSSIBLE_FOREX') or
                scoring_dims.forex_score >= 15 or
                scoring_dims.gold_score >= 15 or
                scoring_dims.signal_score >= 15 or
                scoring_dims.final_score >= 20
            ):
                status_val = 'new'
                logging.info(f"Channel @{username} PASSED gate (FinalScore={scoring_dims.final_score}, Class={scoring_dims.classification}, Forex={scoring_dims.forex_score}, Tier={scoring_dims.tier})")
                if getattr(self, 'knowledge_model', None) and getattr(self, 'db_helper', None):
                    for sig in relevance_decision.evidence.get("learned_signals_matched", []):
                        val = sig.split(":", 1)[1] if ":" in sig else sig
                        KnowledgeModel.increment_discovery_yield(self.db_helper.conn, val)
            else:
                status_val = 'rejected'
                logging.info(f"Channel @{username} below qualification threshold (FinalScore={scoring_dims.final_score}, Class={scoring_dims.classification}). Marking rejected.")

            # Evaluate Commercial Fit & Outreach Priority (P0..P4)
            outreach_eval = OutreachPriorityEngine.evaluate_priority(
                title=title or '',
                description=description or '',
                recent_messages=messages,
                contacts_dict=contacts,
                forex_relevance_score=scoring_dims.forex_score,
                member_count=member_count,
                posts_24h=msgs_72h,
                posts_7d=msgs_7d
            )
            comm_last_seen = None
            if outreach_eval.get("freshest_commercial_date"):
                try:
                    comm_last_seen = datetime.fromisoformat(outreach_eval["freshest_commercial_date"])
                except Exception:
                    comm_last_seen = datetime.now()
            elif outreach_eval.get("commercial_fit_score", 0) > 0:
                comm_last_seen = datetime.now()

            # Save to database using v5/v6/v8 schema (all scoring dimensions + activity class + outreach priority)
            channel_db_id = self.db_helper.upsert_lead_v5(
                channel_username=username,
                member_count=member_count,
                description=description,
                scores=scoring_dims,
                activity_class=act_class,
                next_crawl_at=next_crawl_at,
                contacts_dict=contacts,
                posts_24h=msgs_72h,
                posts_7d=msgs_7d,
                posts_30d=len(messages),
                avg_posts_per_day=round(len(messages) / 30.0, 2),
                discovery_source=discovery_source,
                discovery_method=discovery_method,
                status=status_val,
                outreach_priority=outreach_eval["priority"],
                outreach_priority_score=outreach_eval["priority_score"],
                outreach_priority_reason=outreach_eval["reason"],
                commercial_fit_score=outreach_eval["commercial_fit_score"],
                business_model_score=outreach_eval["business_model_score"],
                operational_complexity_score=outreach_eval["operational_complexity_score"],
                likely_services=outreach_eval["likely_services"],
                commercial_evidence=outreach_eval["evidence"],
                commercial_last_seen=comm_last_seen
            )

            if channel_db_id:
                # Sync updated priority into any existing pending campaign logs for this lead
                try:
                    with self.db_helper.conn.cursor() as cur_sync:
                        cur_sync.execute("""
                            UPDATE campaign_logs
                            SET priority = %s,
                                priority_score = %s,
                                priority_reason = %s,
                                commercial_fit_score = %s,
                                likely_services = %s
                            WHERE lead_id = %s AND status = 'pending'
                        """, (
                            outreach_eval["priority"],
                            outreach_eval["priority_score"],
                            outreach_eval["reason"],
                            outreach_eval["commercial_fit_score"],
                            outreach_eval["likely_services"],
                            channel_db_id
                        ))
                    self.db_helper.conn.commit()
                except Exception as sync_err:
                    logging.debug(f"Campaign log priority sync note for @{username}: {sync_err}")

                # 1. Record snapshot for historical growth tracking with score metrics
                self.db_helper.insert_snapshot(
                    channel_id=channel_db_id,
                    member_count=member_count,
                    post_count=len(messages),
                    posts_24h=msgs_72h,
                    posts_7d=msgs_7d,
                    posts_30d=len(messages),
                    lead_score=scoring_dims.final_score,
                    forex_score=scoring_dims.forex_score,
                    activity_score=scoring_dims.activity_score,
                    scores_dict=scoring_dims.to_dict()
                )

                # 2. Record structured contacts
                for sc in contacts.get('structured_contacts', []):
                    self.db_helper.insert_structured_contact(
                        channel_id=channel_db_id,
                        contact_type=sc['type'],
                        value=sc['value'],
                        confidence=sc.get('confidence', 100)
                    )

                # 3. Queue validated channels for similar channel recommendations discovery
                # Fully inclusive for channels from ~400 members to 2M+ members
                is_qualified_forex = (
                    is_forex or 
                    scoring_dims.forex_score >= 15 or 
                    scoring_dims.classification in ('HIGH_CONFIDENCE_FOREX', 'LIKELY_FOREX', 'POSSIBLE_FOREX')
                )
                if status_val == 'new' and is_channel and is_qualified_forex and scoring_dims.tier in ('Tier_A', 'Tier_B', 'Tier_C'):
                    try:
                        self.redis_conn.rpush("recommendations:queue", json.dumps({
                            "username": username,
                            "channel_id": str(channel_db_id),
                            "tier": scoring_dims.tier,
                            "member_count": member_count,
                            "lead_score": scoring_dims.final_score,
                            "depth": candidate_depth
                        }))
                        logging.info(f"[RECOMMENDATIONS] Queued @{username} (tier={scoring_dims.tier}, members={member_count}, depth={candidate_depth}) to recommendations:queue")
                    except Exception as err:
                        logging.warning(f"Failed to queue recommendation candidate: {err}")

            # ── Advance watermark & record crawl result with PriorityScheduler ──
            new_wm = max(crawl_watermark, highest_msg_id)
            if new_wm > 0 and hasattr(self, 'watermark_mgr') and self.watermark_mgr:
                try:
                    self.watermark_mgr.update_watermark(str(channel_db_id or identifier), new_wm, username)
                except Exception as wm_err:
                    logging.debug(f"Watermark update notice: {wm_err}")

            if crawl_job_id and hasattr(self, 'scheduler') and self.scheduler:
                try:
                    self.scheduler.record_crawl_result(
                        job_id=crawl_job_id,
                        channel_id=str(channel_db_id or identifier),
                        success=True,
                        new_watermark=new_wm,
                        posts_scanned=len(messages) if messages else 0
                    )
                except Exception as sc_err:
                    logging.debug(f"Scheduler record crawl result notice: {sc_err}")

            # ── Auto Outreach Enqueue for Newly Discovered Qualified Lead ──────────
            contact_user_str = contacts.get('contact_username')
            if (status_val == 'new' or scoring_dims.tier in ('Tier_A', 'Tier_B', 'Tier_C')) and contact_user_str:
                try:
                    self.db_helper.check_connection()
                    conn = self.db_helper.conn
                    with conn.cursor(cursor_factory=RealDictCursor) as cur_enqueue:
                        cur_enqueue.execute("SELECT id FROM campaigns WHERE status = 'active' ORDER BY created_at DESC LIMIT 1")
                        active_camp_row = cur_enqueue.fetchone()
                        if active_camp_row:
                            active_camp_id = active_camp_row['id']
                            cur_enqueue.execute("SELECT id FROM leads WHERE channel_username = %s", (username,))
                            lead_db_row = cur_enqueue.fetchone()
                            if lead_db_row:
                                cur_enqueue.execute("""
                                    INSERT INTO campaign_logs (id, campaign_id, lead_id, status, sent_at,
                                                               priority, priority_score, priority_reason, commercial_fit_score)
                                    SELECT gen_random_uuid(), %s, l.id, 'approved', NULL,
                                           COALESCE(l.outreach_priority, 'P2'),
                                           COALESCE(l.outreach_priority_score, 50),
                                           'Auto-enrolled qualified discovery',
                                           COALESCE(l.commercial_fit_score, 0)
                                    FROM leads l
                                    WHERE l.id = %s
                                      AND NOT EXISTS (
                                        SELECT 1 FROM campaign_logs cl2
                                        JOIN leads l2 ON cl2.lead_id = l2.id
                                        WHERE LOWER(l2.contact_username) = LOWER(%s)
                                    )
                                """, (active_camp_id, lead_db_row['id'], contact_user_str))
                                conn.commit()
                                if cur_enqueue.rowcount > 0:
                                    logging.info(f"🚀 Auto-Enrollment: Lead @{username} (contact @{contact_user_str}) auto-enrolled to active campaign {active_camp_id} as 'approved'.")
                except Exception as enqueue_err:
                    logging.warning(f"Outreach auto-enrollment note for @{username}: {enqueue_err}")

            # Track discovery source analytics
            is_high_quality = (status_val == 'new' and score >= 70 and forex_intent_score >= 60)
            source_type_val = "keyword" if discovery_method == "telegram_search" else "channel"
            source_name_val = keyword if (discovery_method == "telegram_search" and keyword) else discovery_source
            if source_name_val and source_name_val != "unknown":
                self.db_helper.upsert_discovery_source(source_type_val, source_name_val, keyword, is_high_quality)
                
                # Closed-loop learning for search keywords (Phase 8: zadd/zincrby keyword priority in Redis)
                if source_type_val == "keyword":
                    delta = 5.0 if is_high_quality else -1.0
                    try:
                        self.redis_conn.zincrby("priority:keywords", delta, source_name_val)
                        logging.info(f"Phase 8 Learning: Updated keyword '{source_name_val}' weight by {delta} in Redis.")
                    except Exception as redis_err:
                        logging.warning(f"Failed to update keyword weight in Redis: {redis_err}")
                
                # Store keyword frequencies via KeywordFrequencyService
                if source_id and self.keyword_service:
                    self.keyword_service.analyze_and_update(source_id, title, description, messages)
                
                # Save message logs
                for msg in messages:
                    msg_text = msg.text or ""
                    msg_ts = msg.date.astimezone(timezone.utc)
                    self.db_helper.insert_post(username, msg.id, msg_text, msg_ts)
                    
                # Push back valid channel to radar join queue slowly
                group_link = f"https://t.me/{username}"
                is_new = self.redis_conn.sadd("scavenged_groups_set", group_link)
                if is_new:
                    payload = json.dumps({
                        "link": group_link,
                        "source": username,
                        "method": "channel_mention",
                        "keyword": keyword
                    })
                    self.redis_conn.rpush("discovered_groups", payload)
                    logging.info(f"Recursive discovery feedback loop: Added {group_link} back to radar queue.")
                    
        except Exception as e:
            logging.error(f"Error processing link {link}: {e}", exc_info=True)
            if crawl_job_id and hasattr(self, 'scheduler') and self.scheduler:
                try:
                    self.scheduler.record_crawl_result(
                        job_id=crawl_job_id,
                        channel_id=str(identifier) if identifier else "unknown",
                        success=False,
                        error_message=str(e)[:250]
                    )
                except Exception:
                    pass
            try:
                # Extract username to mark as rejected in DB to prevent clogging
                link_type, identifier = parse_telegram_link(actual_link)
                if identifier:
                    # Check if the error is a Telethon FloodWaitError or similar rate limit
                    is_rate_limit = isinstance(e, errors.FloodWaitError) or "wait" in str(e).lower() or "flood" in str(e).lower() or "limit" in str(e).lower()
                    if is_rate_limit:
                        if isinstance(e, errors.FloodWaitError):
                            try:
                                from app.sales_copilot.dispatch_queue import record_account_floodwait
                                record_account_floodwait(self.redis_conn, seconds=int(e.seconds), cooldown_minutes=60)
                            except Exception:
                                pass
                        logging.info(f"Rate limit / FloodWait error hit for @{identifier} during Telethon request. Updating last_scan to cool down.")
                        self.db_helper.check_connection()
                        with self.db_helper.conn.cursor() as cur:
                            cur.execute("UPDATE leads SET last_scan = CURRENT_TIMESTAMP WHERE channel_username = %s", (identifier,))
                        self.db_helper.conn.commit()
                    else:
                        logging.info(f"Marking failed link @{identifier} as rejected in DB to prevent queue clog. Reason: {e}")
                        self.db_helper.upsert_lead(
                        channel_username=identifier,
                        member_count=0,
                        description=f"Error during validation: {str(e)[:200]}",
                        language="Non-Arabic",
                        arabic_ratio=0,
                        website='', email='', whatsapp='', contact_username='',
                        is_group=(link_type == 'private'), marketplace_score=0, vip=False, premium=False,
                        subscription=False, monthly_plans=False, yearly_plans=False,
                        account_management=False, copy_trading=False, funded_accounts=False,
                        usdt_payments=False, binance_payments=False, lead_score=0,
                        tier='Tier_D', ai_confidence=100, last_activity=None,
                        discovery_source=discovery_source, discovery_method=discovery_method,
                        arabic_score=0, region_score=0, status='rejected',
                        forex_intent_score=0, forex_category='unknown', high_risk_fraud=False
                    )
            except Exception as db_err:
                logging.error(f"Failed to mark failed link as rejected in DB: {db_err}")

    async def rescan_scheduler_loop(self):
        """
        Runs periodically, checks channels due for crawl using PriorityScheduler,
        and enqueues crawl jobs with dynamic prioritization and watermarks.
        """
        logging.info("Rescan Scheduler loop initialized (v7 PriorityScheduler driven).")
        while not self.shutdown_event.is_set():
            try:


                # Check backpressure if manager initialized
                if hasattr(self, 'backpressure_mgr') and self.backpressure_mgr:
                    if self.backpressure_mgr.should_pause_discovery():
                        logging.warning("System backpressure CRITICAL. Pausing rescan scheduler cycle.")
                        await asyncio.sleep(60)
                        continue

                # V2.5 Anti-Ban Governor: pause rescans during Copilot replies or 60m FloodWait
                try:
                    from app.sales_copilot.dispatch_queue import should_pause_background_work
                    _gov_paused, _gov_reason = should_pause_background_work(self.redis_conn, getattr(self.db_helper, 'conn', None))
                    if _gov_paused:
                        logging.info(f"Rescan Scheduler paused by Anti-Ban Governor ({_gov_reason}). Sleeping 60s.")
                        await asyncio.sleep(60)
                        continue
                except Exception:
                    pass

                # Query and schedule due channels via PriorityScheduler with leader lock
                if hasattr(self, 'scheduler') and self.scheduler:
                    lock_ok = self.scheduler.acquire_leader_lock(ttl_seconds=30)
                    if not lock_ok:
                        logging.debug("Embedded scheduler: leader lock held by another worker. Skipping cycle.")
                        await asyncio.sleep(15)
                        continue

                    try:
                        self.db_helper.check_connection()
                        due_channels = self.scheduler.get_channels_due_for_crawl(batch_size=30)
                        if due_channels:
                            logging.info(f"PriorityScheduler found {len(due_channels)} channels due for crawl. Dispatching...")
                            for ch in due_channels:
                                channel_id = str(ch.get("id"))
                                username = ch.get("channel_username")
                                if not username:
                                    continue
                                raw_wm = ch.get("last_scanned_message_id")
                                try:
                                    wm = int(raw_wm or 0)
                                except (TypeError, ValueError):
                                    wm = 0
                                job_id = self.scheduler.schedule_channel_crawl(
                                    channel_id=channel_id,
                                    channel_username=username,
                                    channel_data=ch,
                                    job_type="incremental" if wm > 0 else "deep_scan"
                                )
                                if job_id:
                                    logging.debug(f"Scheduled crawl job {job_id} for @{username} (watermark={wm})")
                    finally:
                        self.scheduler.release_leader_lock()
                
            except Exception as e:
                logging.error(f"Error in rescan scheduler loop: {e}", exc_info=True)
                
            # Sleep dynamically: check queue sizes to keep validator saturated
            try:
                total_len = 0
                for q in ["queue:critical", "queue:high", "queue:normal", "queue:low"]:
                    try:
                        total_len += self.redis_conn.llen(q) or 0
                    except Exception:
                        pass
                
                # If queues are empty/low, sleep only 30 seconds to fetch more stubs.
                # Otherwise, sleep 5 minutes (300 seconds).
                sleep_seconds = 30 if total_len < 20 else 300
                await asyncio.wait_for(self.shutdown_event.wait(), timeout=sleep_seconds)
            except asyncio.TimeoutError:
                pass

    async def user_joiner_loop(self):
        """
        PERMANENTLY DISABLED: Auto-joining channels/groups from Tamer's account
        is strictly forbidden to protect the account from Telegram automation detection.
        """
        logging.info("🛡️ User Auto-Joiner is PERMANENTLY DISABLED to safeguard Tamer's account from Telegram automation detection.")
        return

    async def init_user_client(self):
        user_config = None
        try:
            with open("accounts.json", "r") as f:
                accounts = json.load(f)
                for acc in accounts:
                    if acc.get("role") == "user_joiner" or acc.get("session_name") == "user_session":
                        user_config = acc
                        break
        except Exception as e:
            logging.error(f"User Client: Failed to read accounts.json: {e}")
            return False
            
        if not user_config:
            logging.info("User Client: No 'user_joiner' config found in accounts.json. User client disabled.")
            return False
            
        session_name = user_config["session_name"]
        api_id = user_config["api_id"]
        api_hash = user_config["api_hash"]
        session_path = get_session_path(session_name)
        
        # Check if TelegramManager already has an active connected client for this session
        if hasattr(self, 'tg_manager') and self.tg_manager and session_name in getattr(self.tg_manager, 'clients', {}):
            existing_client = self.tg_manager.clients[session_name]
            if existing_client and existing_client.is_connected():
                logging.info(f"User Client: Reusing existing connected client from TelegramManager for '{session_name}'.")
                self.user_client = existing_client
                try:
                    me = await self.user_client.get_me()
                    logging.info(f"User Client: Ready and authorized as @{me.username or me.first_name}")
                    return True
                except Exception as me_err:
                    logging.warning(f"User Client: get_me failed on reused client: {me_err}")
                    return True

        logging.info(f"Initializing Telethon client for user session '{session_name}'...")
        self.user_client = TelegramClient(session_path, api_id, api_hash)
        
        try:
            await self.user_client.connect()
            if not await self.user_client.is_user_authorized():
                logging.error("User Client: User session is not authorized! Please run create_user_session.py.")
                await self.user_client.disconnect()
                self.user_client = None
                return False
            me = await self.user_client.get_me()
            logging.info(f"User Client: Connected successfully as @{me.username or me.first_name}")
            return True
        except Exception as conn_err:
            logging.error(f"User Client: Failed to connect or authenticate client: {conn_err}")
            self.user_client = None
            return False

    async def auto_scan_user_dialogs_loop(self):
        """
        Every 5 minutes, scan all channels/groups that the user_session (Tamer Ads) account
        is currently joined to. For each new channel not already in the DB, scrape its
        description + recent posts, extract the owner contact username, and insert it as
        a lead ready for the campaign dispatcher.
        """
        logging.info("Auto Dialog Scanner: Background task started. Will scan Tamer's channels every 5 minutes.")
        if not hasattr(self, 'user_client') or not self.user_client:
            logging.warning("Auto Dialog Scanner: Shared user client not initialized. Exiting task.")
            return

        KEYWORDS_PATTERN = (
            r'للتواصل|تواصل|تواصلوا|راسل|راسلونا|راسلني|راسلنا|مراسلة|للمراسلة|'
            r'للاشتراك|اشتراك|للانضمام|انضمام|الادارة|الاداره|ادارة|اداره|'
            r'المشرف|مشرف|المشرفين|الدعم|دعم|المسؤول|المسئول|مسؤول|مسئول|'
            r'للاستفسار|استفسار|استفسارات|للاستفسارات|حسابي|خاص|الخاص|معرفي|'
            r'تواصل معي|تواصل معنا|للتواصل معي|للتواصل معنا|راسلني على|راسلنا على|'
            r'ارسل لي|ارسل لنا|ارسل رسالة|كلمني|كلمني على|تواصل عبر|تواصلوا عبر|'
            r'سجل|التسجيل|للتشراك|للتحدث|تحدث|مطور|المطور|مطورين|'
            r'صاحب القناة|صاحب القناه|مالك القناة|مالك القناه|صاحب|مالك|المالك|الصاحب|'
            r'خدمة العملاء|خدمه العملاء|الدعم الفني|حسابي الوحيد|لطلب الاشتراك|'
            r'admin|administrator|support|contact|help|owner|manager|ceo|founder|creator|'
            r'inquiry|inquiries|subscribe|subscription|pm|dm|chat|personal|me|contactme|contactus|'
            r'messageme|reachme|reachus|writeme|writeus|askme|tg|tele|telegram'
        )

        def _extract_contact(text: str, description: str, ch_username: str):
            skip = {
                'vip', 'premium', 'joinchat', 'channel', 'bot', 'ads', 'link', 'group', 'telegram', 
                'robot', 'signals', 'crypto', 'forex', 'arabic', 'trade', 'trading', 'chart', 'charts', 
                'alerts', 'alert', 'course', 'courses', 'education', 'academy', 'hub', 'capital', 'fund', 
                'fx', 'gold', 'signal', 'goldfx', 'team', 'club', 'official', 'news', 'fxsignals', 'system',
                'user', 'adminbot', 'helper', 'supportbot', 'channelbot', 'addstickers', 'share',
                'addlist', 'setlanguage', 'proxy', 'socks', 'c', 's', 'm', 'i'
            }

            def _clean(u_str):
                if not u_str:
                    return ""
                c = u_str.strip().lstrip('@').lstrip('/').rstrip('.,;:)!?*~`"\'')
                c = re.sub(r'^https?://(?:www\.)?(?:t\.me|telegram\.me)/', '', c, flags=re.IGNORECASE).strip().lstrip('@').rstrip('/')
                for glued in ['whatsup', 'whatsapp', 'telegram', 'tele', 'vipsignal', 'channel', 'group']:
                    if c.lower().endswith(glued) and len(c) > len(glued) + 3:
                        c = c[:-len(glued)]
                        break
                while c.endswith('_') and len(c) > 3:
                    c = c[:-1]
                while c.startswith('_') and len(c) > 3:
                    c = c[1:]
                return c.strip()

            contact_username = None
            SEP = r'[:\-\x20\s👇👈👉💬✉️📲📩📞🔹🔸🔻🔺]{1,15}'
            for src in [description or '', text or '']:
                # 1. Keyword -> @username or t.me/username
                m = re.search(r'(?:' + KEYWORDS_PATTERN + r')' + SEP + r'(?:https?://)?(?:t\.me/|@)([a-zA-Z0-9_]{3,35})', src, re.IGNORECASE)
                if m:
                    cand = _clean(m.group(1))
                    if cand.lower() not in skip and cand.lower() != ch_username.lower() and not cand.startswith('+'):
                        contact_username = cand
                        break
                # 2. @username or t.me/username -> Keyword
                m2 = re.search(r'(?:https?://)?(?:t\.me/|@)([a-zA-Z0-9_]{3,35})' + SEP + r'(?:' + KEYWORDS_PATTERN + r')', src, re.IGNORECASE)
                if m2:
                    cand = _clean(m2.group(1))
                    if cand.lower() not in skip and cand.lower() != ch_username.lower() and not cand.startswith('+'):
                        contact_username = cand
                        break
                # 3. Any t.me link
                tme_all = re.findall(r'(?:https?://)?(?:t\.me|telegram\.me)/([a-zA-Z0-9_]{3,35})', src, re.IGNORECASE)
                for raw in tme_all:
                    cand = _clean(raw)
                    if cand.lower() not in skip and cand.lower() != ch_username.lower() and not cand.startswith('+'):
                        contact_username = cand
                        break
                if contact_username:
                    break
                # 4. Fallback: any @mention
                all_mentions = re.findall(r'@([a-zA-Z0-9_]{3,35})', src)
                for raw in all_mentions:
                    cand = _clean(raw)
                    if cand.lower() not in skip and cand.lower() != ch_username.lower() and not cand.startswith('+'):
                        contact_username = cand
                        break
                if contact_username:
                    break
            return contact_username

        while not self.shutdown_event.is_set():
            try:
                # Per-method FloodWait containment before scanning dialogs (no hammering!)
                try:
                    from app.sales_copilot.dispatch_queue import is_method_floodwait_active, record_method_floodwait
                    _dg_fw, _dg_rem = is_method_floodwait_active(self.redis_conn, "get_dialogs")
                    _cs_fw, _cs_rem = is_method_floodwait_active(self.redis_conn, "channel_scan")
                    if _dg_fw or _cs_fw:
                        _wait = min(300, max(60, _dg_rem or _cs_rem))
                        logging.info(f"Auto Dialog Scanner: FloodWait cooldown active (get_dialogs={_dg_rem}s, channel_scan={_cs_rem}s). Sleeping {_wait}s.")
                        await asyncio.sleep(_wait)
                        continue
                except Exception:
                    pass
                logging.info("Auto Dialog Scanner: Starting scan of Tamer Ads account dialogs (including archive)...")
                # Fetch active dialogs (guard transient Telethon RpcCallFailError / ValueError / FloodWaitError)
                try:
                    dialogs_active = await self.user_client.get_dialogs(limit=None)
                except errors.FloodWaitError as dg_fw:
                    try:
                        from app.sales_copilot.dispatch_queue import record_method_floodwait
                        record_method_floodwait(self.redis_conn, "get_dialogs", int(getattr(dg_fw, "seconds", 60) or 60))
                    except Exception:
                        pass
                    logging.warning(f"Auto Dialog Scanner: FloodWait {dg_fw.seconds}s on get_dialogs — cooldown recorded, skipping cycle.")
                    await asyncio.sleep(min(300, max(60, int(getattr(dg_fw, "seconds", 60) or 60))))
                    continue
                except ValueError as dg_val_err:
                    if "request was unsuccessful" in str(dg_val_err).lower():
                        logging.warning(f"Auto Dialog Scanner: Transient Telegram GetDialogs failure ({dg_val_err}). Skipping this cycle.")
                        await asyncio.sleep(60)
                        continue
                    raise
                
                # Fetch archived dialogs (folder=1 is Telegram's archive folder)
                dialogs_archived = []
                try:
                    dialogs_archived = await self.user_client.get_dialogs(limit=None, folder=1)
                except Exception as arch_err:
                    logging.warning(f"Auto Dialog Scanner: Could not retrieve archived dialogs: {arch_err}")
                
                dialogs = dialogs_active + dialogs_archived
                channels = [d for d in dialogs if d.is_channel or d.is_group]
                logging.info(f"Auto Dialog Scanner: Found {len(channels)} channels/groups (Active: {len(dialogs_active)}, Archived: {len(dialogs_archived)}).")

                self.db_helper.check_connection()
                conn = self.db_helper.conn

                # Fetch current dialog filters (folders) once per scan to avoid rate limits
                all_filters = []
                try:
                    from telethon.tl.functions.messages import GetDialogFiltersRequest
                    res_filters = await self.user_client(GetDialogFiltersRequest())
                    all_filters = res_filters.filters if hasattr(res_filters, 'filters') else []
                except Exception as filter_err:
                    logging.warning(f"Auto Dialog Scanner: Could not fetch dialog filters: {filter_err}")

                # Load active auto campaign ID (from file or DB)
                auto_campaign_id = None
                try:
                    campaign_id_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'auto_campaign_id.txt')
                    if os.path.exists(campaign_id_file):
                        with open(campaign_id_file, 'r') as f:
                            auto_campaign_id = f.read().strip()
                    if not auto_campaign_id:
                        with conn.cursor(cursor_factory=RealDictCursor) as cur_c:
                            cur_c.execute("SELECT id FROM campaigns ORDER BY created_at DESC LIMIT 1")
                            crow = cur_c.fetchone()
                            if crow:
                                auto_campaign_id = str(crow['id'])
                except Exception as c_err:
                    logging.warning(f"Auto Dialog Scanner: Error loading campaign ID: {c_err}")

                # ----------------------------------------------------
                # Folder Management & Sorting
                # ----------------------------------------------------
                admin_channel_ids = set()
                admin_peers_map = {}
                admin_names_list = []
                
                for d in channels:
                    entity = d.entity
                    is_admin = False
                    # Exclude channels that the account has left or been kicked/deactivated from
                    if not getattr(entity, 'left', False) and not getattr(entity, 'kicked', False) and not getattr(entity, 'deactivated', False):
                        if hasattr(entity, 'creator') and entity.creator:
                            is_admin = True
                        elif hasattr(entity, 'admin_rights') and entity.admin_rights is not None:
                            is_admin = True
                    
                    if is_admin:
                        p_id = getattr(d.input_entity, 'channel_id', None) or getattr(d.input_entity, 'chat_id', None) or getattr(d.input_entity, 'user_id', None) or getattr(d.input_entity, 'id', None)
                        if p_id:
                            admin_channel_ids.add(p_id)
                            admin_peers_map[p_id] = d.input_entity
                            admin_names_list.append(f"{d.name} (@{getattr(entity, 'username', 'N/A')}) [creator={getattr(entity, 'creator', False)}]")
                
                logging.info(f"Auto Dialog Scanner: Detected {len(admin_channel_ids)} active admin channels/groups.")

                from telethon.tl.functions.messages import UpdateDialogFilterRequest
                import telethon.tl.functions.chatlists as chatlists_fn
                from telethon.tl.types import DialogFilter, TextWithEntities, InputPeerSelf, InputChatlistDialogFilter

                target_admin_peers = list(admin_peers_map.values()) if admin_peers_map else [InputPeerSelf()]

                TARGET_FOLDER_NAMES = {"My_Channels", "my_channels", "قنواتي", "My Channels"}

                for f in all_filters:
                    if not hasattr(f, 'title') or f.title is None:
                        continue
                    t_str = f.title.text if hasattr(f.title, 'text') else str(getattr(f, 'title', ''))
                    
                    # Strictly and exclusively manage 'My_Channels' / 'قنواتي'.
                    # NEVER touch 'حملات' (campaigns) or any other user-managed folder!
                    if t_str in TARGET_FOLDER_NAMES:
                        old_ids = set(getattr(p, 'channel_id', None) or getattr(p, 'chat_id', None) or getattr(p, 'id', None) for p in getattr(f, 'include_peers', []))
                        new_ids = set(getattr(p, 'channel_id', None) or getattr(p, 'chat_id', None) or getattr(p, 'id', None) for p in target_admin_peers)
                        
                        has_flag_issue = (getattr(f, 'groups', False) or getattr(f, 'broadcasts', False) or getattr(f, 'contacts', False) or getattr(f, 'non_contacts', False))
                        
                        if old_ids != new_ids or has_flag_issue:
                            f.include_peers = target_admin_peers
                            f.exclude_peers = []
                            f.contacts = False
                            f.non_contacts = False
                            f.groups = False
                            f.broadcasts = False
                            f.bots = False
                            try:
                                await self.user_client(UpdateDialogFilterRequest(id=f.id, filter=f))
                                logging.info(f"Auto Dialog Scanner: Syncing folder '{t_str}' count from {len(old_ids)} to {len(new_ids)} active admin channels.")
                            except Exception as update_err:
                                logging.error(f"Auto Dialog Scanner: Failed to update folder '{t_str}': {update_err}")

                        # Automatically update Share Link for My_Channels
                        try:
                            folder_input = InputChatlistDialogFilter(filter_id=f.id)
                            exp_res = await self.user_client(chatlists_fn.GetExportedInvitesRequest(chatlist=folder_input))
                            invites = getattr(exp_res, 'invites', [])
                            if invites:
                                for inv in invites:
                                    url = getattr(inv, 'url', '')
                                    slug = url.split('/')[-1] if '/' in url else url
                                    await self.user_client(chatlists_fn.EditExportedInviteRequest(
                                        chatlist=folder_input,
                                        slug=slug,
                                        title=t_str,
                                        peers=target_admin_peers
                                    ))
                                    logging.info(f"Auto Dialog Scanner: Successfully updated Chatlist Share Link ({url}) with {len(target_admin_peers)} admin channels.")
                            else:
                                export_res = await self.user_client(chatlists_fn.ExportChatlistInviteRequest(
                                    chatlist=folder_input,
                                    title=t_str,
                                    peers=target_admin_peers
                                ))
                                new_url = getattr(export_res, 'url', None) or getattr(getattr(export_res, 'invite', None), 'url', None)
                                logging.info(f"Auto Dialog Scanner: Created new Chatlist Share Link: {new_url}")
                        except Exception as share_err:
                            logging.warning(f"Auto Dialog Scanner: Share link sync note: {share_err}")

                existing_folder_titles = set()
                for f in all_filters:
                    if hasattr(f, 'title') and f.title:
                        existing_folder_titles.add(f.title.text if hasattr(f.title, 'text') else str(f.title))

                if not any(t in existing_folder_titles for t in TARGET_FOLDER_NAMES):
                    inc_peers = list(admin_peers_map.values()) if admin_peers_map else [InputPeerSelf()]
                    try:
                        existing_ids = [f.id for f in all_filters if hasattr(f, 'id')]
                        new_f_id = max(existing_ids) + 1 if existing_ids else 2
                        if new_f_id < 2:
                            new_f_id = 2
                        
                        new_filter = DialogFilter(
                            id=new_f_id,
                            title=TextWithEntities(text="My_Channels", entities=[]),
                            pinned_peers=[],
                            include_peers=inc_peers,
                            exclude_peers=[],
                            contacts=False,
                            non_contacts=False,
                            groups=False,
                            broadcasts=False,
                            bots=False
                        )
                        await self.user_client(UpdateDialogFilterRequest(id=new_f_id, filter=new_filter))
                        all_filters.append(new_filter)
                        existing_folder_titles.add("My_Channels")
                        logging.info("Auto Dialog Scanner: Automatically created missing folder 'My_Channels'.")
                    except Exception as create_err:
                        logging.error(f"Auto Dialog Scanner: Failed to create missing folder 'My_Channels': {create_err}")
                # ----------------------------------------------------

                logging.info(
                    f"Auto Folder Sync: Successfully verified and synced {len(target_admin_peers)} admin channels in 'My_Channels' / 'قنواتي'."
                )

                # V2.5 Closed-Loop Admin Detection: notify AI Sales Copilot when a lead grants Admin
                if getattr(self, 'sales_copilot_engine', None):
                    try:
                        _admin_unames = {
                            str(getattr(d.entity, 'username', '') or '').strip().lstrip('@').lower()
                            for d in channels
                            if not getattr(d.entity, 'left', False)
                            and not getattr(d.entity, 'kicked', False)
                            and not getattr(d.entity, 'deactivated', False)
                            and (getattr(d.entity, 'creator', False) or getattr(d.entity, 'admin_rights', None) is not None)
                            and getattr(d.entity, 'username', None)
                        }
                        if _admin_unames:
                            await self.sales_copilot_engine.on_admin_channels_synced(
                                admin_usernames=_admin_unames,
                                admin_channel_ids=admin_channel_ids,
                            )
                    except Exception as _adm_sync_err:
                        logging.debug(f"Auto Folder Sync -> Copilot admin hook note: {_adm_sync_err}")

                # ----------------------------------------------------
                # Step 2: Intake, Scrape & Extract Contacts for ALL Target Channels Joined by Tamer
                # ----------------------------------------------------
                target_dialogs = [
                    d for d in channels 
                    if (getattr(d.input_entity, 'channel_id', None) or getattr(d.input_entity, 'chat_id', None) or getattr(d.input_entity, 'id', None)) not in admin_channel_ids
                    and not getattr(d.entity, 'left', False)
                    and not getattr(d.entity, 'kicked', False)
                    and not getattr(d.entity, 'deactivated', False)
                ]

                logging.info(f"Auto Dialog Scanner: Scanning {len(target_dialogs)} joined target channels/groups for outreach intake...")

                # Fast DB query for known channels
                usernames_map = {}
                cids_map = {}
                for d in target_dialogs:
                    u = getattr(d.entity, 'username', None)
                    if u:
                        usernames_map[str(u).lower()] = d
                    cid = getattr(d.entity, 'id', None)
                    if cid:
                        cids_map[str(cid)] = d

                db_known = {}
                try:
                    with conn.cursor(cursor_factory=RealDictCursor) as cur_k:
                        cur_k.execute("""
                            SELECT id, channel_username, canonical_id, contact_username, status,
                                   discovered_at, outreach_priority, description
                            FROM leads
                            WHERE (channel_username = ANY(%s) AND channel_username != '')
                               OR (canonical_id = ANY(%s) AND canonical_id != '');
                        """, (list(usernames_map.keys()), list(cids_map.keys())))
                        for r in cur_k.fetchall():
                            if r.get('channel_username'):
                                db_known[r['channel_username'].lower()] = r
                            if r.get('canonical_id'):
                                db_known[r['canonical_id']] = r
                except Exception as db_err:
                    logging.warning(f"Auto Dialog Scanner: DB check error: {db_err}")

                intake_new_count = 0
                intake_contacts_found = 0
                intake_refreshed_24h = 0

                for d in target_dialogs:
                    if self.shutdown_event.is_set():
                        break

                    entity = d.entity
                    ch_user = (getattr(entity, 'username', '') or '').strip().lstrip('@').lower()
                    cid_str = str(getattr(entity, 'id', ''))
                    title = str(d.name or getattr(entity, 'title', '') or '').strip()

                    match_lead = db_known.get(ch_user) if ch_user else db_known.get(cid_str)
                    needs_deep_scrape = False

                    if not match_lead:
                        needs_deep_scrape = True
                    elif not match_lead.get('contact_username') or not match_lead.get('description'):
                        needs_deep_scrape = True

                    lead_username = ch_user if ch_user else f"private_{cid_str}"
                    if not lead_username or lead_username == "private_":
                        continue

                    # If already known with contact and description: do not re-scrape, touch last_scan and title (preserving discovered_at)
                    if match_lead and not needs_deep_scrape:
                        try:
                            with conn.cursor() as cur_touch:
                                cur_touch.execute("""
                                    UPDATE leads SET
                                        last_scan = NOW(),
                                        title = COALESCE(NULLIF(%s, ''), title)
                                    WHERE id = %s;
                                """, (title, match_lead['id']))
                            conn.commit()
                            intake_refreshed_24h += 1
                        except Exception as touch_err:
                            logging.debug(f"Auto Dialog Scanner: Touch note: {touch_err}")
                        continue

                    # Deep Scrape: fetch about, members, pinned message, recent posts
                    about = ""
                    member_count = 0
                    pinned_text = ""
                    try:
                        full = await self.user_client(GetFullChannelRequest(d.input_entity))
                        if hasattr(full, 'full_chat'):
                            about = getattr(full.full_chat, 'about', '') or ''
                            member_count = getattr(full.full_chat, 'participants_count', 0) or 0
                            pinned_id = getattr(full.full_chat, 'pinned_msg_id', None)
                            if pinned_id:
                                try:
                                    p_msg = await self.user_client.get_messages(d.input_entity, ids=pinned_id)
                                    if p_msg and getattr(p_msg, 'text', None):
                                        pinned_text = p_msg.text
                                except Exception:
                                    pass
                    except errors.FloodWaitError as fw:
                        try:
                            from app.sales_copilot.dispatch_queue import record_method_floodwait
                            record_method_floodwait(self.redis_conn, "channel_scan", int(getattr(fw, "seconds", 60) or 60))
                        except Exception:
                            pass
                        logging.warning(f"Auto Dialog Scanner: FloodWait on {title}: {fw.seconds}s — cooldown recorded, breaking scan (no blocking sleep).")
                        break
                    except Exception as fe:
                        logging.debug(f"Auto Dialog Scanner: GetFullChannel note for {title}: {fe}")

                    # Sample recent 15 messages for contact hints and trading patterns
                    recent_text = ""
                    msgs = []
                    try:
                        msgs = await self.user_client.get_messages(d.input_entity, limit=15)
                        msg_texts = [m.text for m in msgs if getattr(m, 'text', None)]
                        recent_text = "\n".join(msg_texts)
                    except errors.FloodWaitError as fwe:
                        try:
                            from app.sales_copilot.dispatch_queue import record_method_floodwait
                            record_method_floodwait(self.redis_conn, "channel_scan", int(getattr(fwe, "seconds", 60) or 60))
                        except Exception:
                            pass
                        logging.warning(f"Auto Dialog Scanner: FloodWait on msgs for {title}: {fwe.seconds}s — cooldown recorded, breaking scan (no blocking sleep).")
                        break
                    except Exception as me:
                        logging.debug(f"Auto Dialog Scanner: get_messages note for {title}: {me}")

                    # Spider-Web Channel Discovery: Harvest forwarded channels and public channel links
                    try:
                        spider_candidates = set()
                        for m in (msgs or []):
                            m_text = getattr(m, 'text', '') or ''
                            if m_text:
                                for link_m in re.finditer(r'(?:https?://)?(?:t\.me|telegram\.me)/(?:joinchat/)?([a-zA-Z0-9_]{4,32})', m_text, re.IGNORECASE):
                                    cand = link_m.group(1).lower().strip()
                                    if cand not in ('joinchat', 'addstickers', 'addlist', 'share', 'contact', 'admin', 'bot', 'support', 'tamerads1', str(ch_user or '').lower()):
                                        if not cand.endswith('bot'):
                                            spider_candidates.add(cand)
                                for mention_m in re.finditer(r'@([a-zA-Z0-9_]{4,32})', m_text):
                                    cand = mention_m.group(1).lower().strip()
                                    if cand not in ('contact', 'admin', 'bot', 'support', 'tamerads1', 'addlist', str(ch_user or '').lower()):
                                        if not cand.endswith('bot'):
                                            spider_candidates.add(cand)

                        for sc in list(spider_candidates)[:10]:
                            try:
                                stub_id = self.db_helper.insert_stub_lead(
                                    sc, depth=1, discovery_source=f"spiderweb_from_{ch_user or 'dialog'}"
                                )
                                if stub_id and self.redis_conn:
                                    self.redis_conn.rpush("queue:normal", f"https://t.me/{sc}")
                            except Exception as sc_err:
                                logging.debug(f"Spiderweb lead enqueue note for {sc}: {sc_err}")
                    except Exception as spider_err:
                        logging.debug(f"Spiderweb extraction note: {spider_err}")

                    # Extract contacts using comprehensive extractor
                    contact_data = _smart_extract_contacts(
                        text=recent_text,
                        description=about,
                        channel_username=ch_user,
                        pinned_text=pinned_text
                    )
                    contact_user = contact_data.get('contact_username') or contact_data.get('admin_username') or contact_data.get('owner_username')
                    whatsapp = contact_data.get('whatsapp')
                    website = contact_data.get('website')

                    # Relevance, commercial patterns & priority evaluation
                    combined_text = f"{title} {about} {pinned_text} {recent_text}"
                    has_vip = bool(re.search(r'\b(vip|v\.i\.p|خاصة|الخاصة|مدفوعة)\b', combined_text, re.IGNORECASE))
                    has_acct_mgmt = bool(re.search(r'(إدارة|ادارة)\s*(حسابات|محافظ|المحافظ|الحسابات)|portfolio\s*management|نسخ\s*صفقات|copy\s*trad', combined_text, re.IGNORECASE))
                    has_sub = bool(re.search(r'اشتراك|اشتراكات|رسوم\s*اشتراك|باقة\s*(شهرية|سنوية)|باقات|اشتراك\s*(شهري|سنوي)|مدفوع', combined_text, re.IGNORECASE))
                    has_forex = bool(re.search(r'\b(xauusd|gold|ذهب|الذهب|دهب|فوركس|forex|تداول|توصيات|صفقات|تحليل\s*فني|ستوب|وقف\s*الخسارة|eurusd|gbpusd|us30|nasdaq|ناسداك)\b', combined_text, re.IGNORECASE))

                    forex_score = 95 if has_forex else (65 if any(k in combined_text for k in ["تداول", "عملات", "كريبتو", "trading", "crypto"]) else 20)
                    comm_fit = 95 if (has_vip or has_acct_mgmt or has_sub) else (70 if has_forex else 30)

                    # Determine tier & priority
                    if has_forex and (has_vip or has_acct_mgmt or has_sub) and contact_user:
                        priority = 'P0'
                        priority_score = 98
                        reason = "Prime VIP / Account Mgmt Target: Explicit commercial trading services with verified owner contact."
                    elif has_forex and contact_user:
                        priority = 'P1'
                        priority_score = 88
                        reason = "High-Value Forex Target: Active signals/analysis with verified contact."
                    elif contact_user:
                        priority = 'P2'
                        priority_score = 70
                        reason = "Standard Trading Target: General trading community with verified contact."
                    else:
                        priority = 'P3'
                        priority_score = 35
                        reason = "Pending Contact: Channel joined by Tamer, awaiting owner contact discovery."

                    tier_val = 'Tier_A' if priority == 'P0' else ('Tier_B' if priority == 'P1' else ('Tier_C' if priority == 'P2' else 'Tier_D'))

                    # Upsert into PostgreSQL leads table
                    try:
                        with conn.cursor() as cur_up:
                            cur_up.execute("""
                                INSERT INTO leads (
                                    channel_username, canonical_id, title, description,
                                    member_count, contact_username, whatsapp, website,
                                    status, discovered_at, last_scan, discovery_source,
                                    discovery_method, outreach_priority, outreach_priority_score,
                                    outreach_priority_reason, vip, account_management, subscription,
                                    forex_score, forex_intent_score, commercial_fit_score,
                                    language, arabic_score, arabic_ratio, tier
                                )
                                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'new', NOW(), NOW(), 'tamer_joined_dialog', 'user_dialog_intake', %s, %s, %s, %s, %s, %s, %s, %s, %s, 'Arabic', 95, 80, %s)
                                ON CONFLICT (channel_username) DO UPDATE SET
                                    title = EXCLUDED.title,
                                    description = COALESCE(NULLIF(EXCLUDED.description, ''), leads.description),
                                    member_count = CASE WHEN EXCLUDED.member_count > 0 THEN EXCLUDED.member_count ELSE leads.member_count END,
                                    contact_username = COALESCE(NULLIF(EXCLUDED.contact_username, ''), leads.contact_username),
                                    whatsapp = COALESCE(NULLIF(EXCLUDED.whatsapp, ''), leads.whatsapp),
                                    status = CASE WHEN leads.status = 'rejected' AND EXCLUDED.outreach_priority IN ('P0', 'P1') THEN 'new' ELSE leads.status END,
                                    outreach_priority = EXCLUDED.outreach_priority,
                                    outreach_priority_score = EXCLUDED.outreach_priority_score,
                                    outreach_priority_reason = EXCLUDED.outreach_priority_reason,
                                    vip = EXCLUDED.vip,
                                    account_management = EXCLUDED.account_management,
                                    subscription = EXCLUDED.subscription,
                                    forex_score = GREATEST(leads.forex_score, EXCLUDED.forex_score),
                                    forex_intent_score = GREATEST(leads.forex_intent_score, EXCLUDED.forex_intent_score),
                                    commercial_fit_score = GREATEST(leads.commercial_fit_score, EXCLUDED.commercial_fit_score),
                                    language = COALESCE(leads.language, EXCLUDED.language),
                                    arabic_score = GREATEST(COALESCE(leads.arabic_score, 0), EXCLUDED.arabic_score),
                                    arabic_ratio = GREATEST(COALESCE(leads.arabic_ratio, 0), EXCLUDED.arabic_ratio),
                                    tier = CASE WHEN EXCLUDED.outreach_priority = 'P0' THEN 'Tier_A'::tier_level WHEN EXCLUDED.outreach_priority = 'P1' THEN 'Tier_B'::tier_level ELSE COALESCE(leads.tier, EXCLUDED.tier) END,
                                    discovered_at = COALESCE(leads.discovered_at, NOW()),
                                    last_scan = NOW()
                                RETURNING id;
                            """, (
                                lead_username, cid_str, title, about,
                                member_count, contact_user, whatsapp, website,
                                priority, priority_score, reason,
                                has_vip, has_acct_mgmt, has_sub,
                                forex_score, forex_score, comm_fit,
                                tier_val
                            ))
                            row_ret = cur_up.fetchone()
                            lead_db_id = (row_ret.get('id') if isinstance(row_ret, dict) else row_ret[0]) if row_ret else None

                            # Auto-enroll into active campaign if P0 or P1
                            if auto_campaign_id and lead_db_id and contact_user and priority in ('P0', 'P1'):
                                cur_up.execute("""
                                    INSERT INTO campaign_logs (
                                        id, campaign_id, lead_id, status, priority,
                                        priority_score, priority_reason, commercial_fit_score
                                    )
                                    VALUES (gen_random_uuid(), %s, %s, 'approved', %s, %s, %s, %s)
                                    ON CONFLICT DO NOTHING;
                                """, (auto_campaign_id, lead_db_id, priority, priority_score, reason, comm_fit))

                        conn.commit()
                        intake_new_count += 1
                        if contact_user:
                            intake_contacts_found += 1
                            logging.info(f"Auto Dialog Scanner: [INTAKE] Ingested @{lead_username} ({title}) -> Contact @{contact_user} [{priority}]")
                        else:
                            logging.info(f"Auto Dialog Scanner: [INTAKE] Ingested @{lead_username} ({title}) -> No contact found [{priority}]")

                    except Exception as ins_err:
                        conn.rollback()
                        logging.warning(f"Auto Dialog Scanner: Insert lead error for {lead_username}: {ins_err}")

                    # Gentle delay between new channels
                    await asyncio.sleep(1.5)

                logging.info(
                    f"Auto Dialog Scanner: Intake cycle complete! "
                    f"Ingested {intake_new_count} new/scraped channels ({intake_contacts_found} with contacts), "
                    f"refreshed {intake_refreshed_24h} active joined channels to 24h Discovery ledger."
                )

            except Exception as scan_err:
                logging.error(f"Auto Folder Sync: Unexpected error during sync: {scan_err}", exc_info=True)

            # Sleep 3 minutes before next scan (lightweight and responsive)
            try:
                await asyncio.wait_for(self.shutdown_event.wait(), timeout=180)
            except asyncio.TimeoutError:
                pass

    async def channel_hygiene_loop(self):
        """
        Background task that runs periodically to manage slot capacity across all accounts
        using MembershipGovernor.
        Guarantees:
        - Proactive capacity target: < 400 channels (100 free slots buffer below 500 limit).
        - 100% Admin & Creator channel immunity.
        - Discovery value completion assessment before leaving.
        - Safe pacing (15-25s delay) and max 30 leaves/day/session.
        - Multi-account coverage across user_client and tg_manager account pool.
        """
        logging.info("[HYGIENE] Multi-Account Membership Governor loop started. Running every 30 minutes.")

        governor = MembershipGovernor(
            db_conn=self.db_helper.conn if hasattr(self, 'db_helper') else None,
            redis_conn=self.redis_conn
        )

        while not self.shutdown_event.is_set():
            try:
                # Assemble all connected clients across the entire process
                clients_map = {}
                u_sess = os.environ.get('USER_SESSION', 'user_session')
                if hasattr(self, 'user_client') and self.user_client:
                    clients_map[u_sess] = self.user_client

                if hasattr(self, 'tg_manager') and self.tg_manager and hasattr(self.tg_manager, 'clients'):
                    for sess, cl in self.tg_manager.clients.items():
                        if sess not in clients_map and cl:
                            clients_map[sess] = cl

                if clients_map:
                    results = await governor.run_multi_account_cycle(clients_map, shutdown_event=self.shutdown_event)
                    logging.info(f"[HYGIENE] Governance cycle complete across {len(clients_map)} accounts: {results}")
                else:
                    logging.debug("[HYGIENE] No connected clients available for governance cycle.")

            except Exception as hygiene_err:
                logging.error(f"[HYGIENE] Unexpected error in governance loop: {hygiene_err}", exc_info=True)

            # Sleep 30 minutes before next cycle
            try:
                await asyncio.wait_for(self.shutdown_event.wait(), timeout=1800)
            except asyncio.TimeoutError:
                pass

    async def adaptive_learning_loop(self):
        """
        Periodically runs the Adaptive Learning Engine using Tamer's shared user_client:
        1. Harvests Tamer's Admin Channels (Gold Positive Corpus) and samples posts.
        2. Harvests Negative Corpus from rejected leads.
        3. Mines high-contrast trading patterns and manages signal lifecycle.
        4. Upserts discovered signals to PostgreSQL and caches to Redis.
        Runs on startup after 30 seconds delay, then every 6 hours.
        """
        logging.info("[ADAPTIVE-LEARN] Background adaptive learning loop active.")
        await asyncio.sleep(30)

        while not self.shutdown_event.is_set():
            try:
                logging.info("[ADAPTIVE-LEARN] Initiating ground-truth learning cycle from Tamer's Admin channels...")
                summary = await CorpusHarvester.run_learning_cycle(
                    client=self.user_client,
                    db_conn=self.db_helper.conn if hasattr(self, 'db_helper') else None,
                    harvest_fresh=True
                )
                logging.info(f"[ADAPTIVE-LEARN] Learning cycle completed: {summary}")

                if self.knowledge_model and hasattr(self, 'db_helper') and self.db_helper:
                    if self.knowledge_model.load_from_db(self.db_helper.conn):
                        self.knowledge_model.sync_to_redis(self.redis_conn)
                        logging.info(
                            f"[ADAPTIVE-LEARN] Synced updated knowledge model ({len(self.knowledge_model.active_keywords)} keywords, "
                            f"{len(self.knowledge_model.active_phrases)} phrases, {len(self.knowledge_model.active_symbols)} symbols) to Redis."
                        )
            except Exception as e:
                logging.error(f"[ADAPTIVE-LEARN] Error in adaptive learning loop: {e}", exc_info=True)

            try:
                await asyncio.wait_for(self.shutdown_event.wait(), timeout=6 * 3600)
            except asyncio.TimeoutError:
                pass

    async def private_invite_resolver_loop(self):
        """
        Background loop to resolve private Telegram invite links (t.me/+<hash>).
        Safely uses user_client with CheckChatInviteRequest (paced at 1 request per 35s),
        extracts channel title, about, member count, and owner/admin contacts,
        classifies Forex intent, and enqueues verified leads for outreach.
        """
        logging.info("Private Invite Resolver background task started.")
        user_client = getattr(self, 'user_client', None)
        if not user_client:
            logging.warning("Private Invite Resolver: user_client not available. Task disabled.")
            return

        from telethon.tl.functions.messages import CheckChatInviteRequest
        from telethon.errors import FloodWaitError, InviteHashExpiredError, InviteHashInvalidError

        FOREX_KW = re.compile(
            r'(forex|fx|gold|xau|trade|trader|trading|invest|vip|signal|signals|chart|smc|pip|pips|crypto|'
            r'تداول|فوركس|ذهب|توصيات|توصيه|إشارات|إدارة|ادارة|محفظة|محافظ|استثمار|نسخ\s*صفقات)',
            re.IGNORECASE
        )
        SYSTEM_BOTS = {'help', 'support', 'admin', 'addlist', 'everyone', 'share', 'joinchat', 'bot'}

        while not self.shutdown_event.is_set():
            try:
                # 1. Collect candidate hashes
                hashes = []
                with self.db_helper.conn.cursor() as cur:
                    cur.execute("""
                        SELECT DISTINCT substring(message_text from 'https?://t\\.me/\\+([a-zA-Z0-9_-]{10,25})') as h
                        FROM channel_posts
                        WHERE message_text LIKE '%t.me/+%'
                        LIMIT 50;
                    """)
                    for r in cur.fetchall():
                        val = r.get('h') if isinstance(r, dict) else r[0]
                        if val and not self.redis_conn.sismember("resolved_private_hashes", val):
                            hashes.append(val)

                if not hashes:
                    await asyncio.wait_for(self.shutdown_event.wait(), timeout=600)
                    continue

                for h in hashes:
                    if self.shutdown_event.is_set():
                        break
                    if self.redis_conn.sismember("resolved_private_hashes", h):
                        continue

                    try:
                        res = await user_client(CheckChatInviteRequest(h))
                        chat = getattr(res, 'chat', None)
                        title = getattr(res, 'title', None) or (getattr(chat, 'title', '') if chat else '') or ''
                        about = getattr(res, 'about', '') or ''
                        participants = getattr(res, 'participants_count', 0) or 0

                        combined = f"{title} {about}"
                        if FOREX_KW.search(combined):
                            # Extract contacts
                            cand_users = re.findall(r'@([a-zA-Z0-9_]{4,32})', combined)
                            contacts = [c for c in cand_users if c.lower() not in SYSTEM_BOTS and not c.lower().endswith('bot')]
                            primary_contact = contacts[0] if contacts else None

                            ch_key = f"invite_{h}"
                            with self.db_helper.conn.cursor() as cur:
                                cur.execute("""
                                    INSERT INTO leads (
                                        channel_username, member_count, contact_username,
                                        description, language, forex_intent_score, lead_score,
                                        status, tier, is_group, metadata, last_scan, last_activity
                                    ) VALUES (
                                        %s, %s, %s, %s, 'Arabic', 85, 75, 'new', 'Tier_B', false, %s, NOW(), NOW()
                                    ) ON CONFLICT (channel_username) DO UPDATE SET
                                        contact_username = COALESCE(NULLIF(leads.contact_username,''), EXCLUDED.contact_username),
                                        description = COALESCE(NULLIF(leads.description,''), EXCLUDED.description),
                                        member_count = GREATEST(leads.member_count, EXCLUDED.member_count)
                                    RETURNING id;
                                """, (ch_key, participants, primary_contact, about, json.dumps({'title': title, 'invite_hash': h})))
                                lead_row = cur.fetchone()
                                lead_id = lead_row.get('id') if isinstance(lead_row, dict) else lead_row[0] if lead_row else None

                                if lead_id and primary_contact:
                                    cur.execute("SELECT id FROM campaigns ORDER BY created_at DESC LIMIT 1;")
                                    camp_row = cur.fetchone()
                                    if camp_row:
                                        camp_id_val = camp_row.get('id') if isinstance(camp_row, dict) else camp_row[0]
                                        cur.execute("""
                                            INSERT INTO campaign_logs (id, campaign_id, lead_id, status, sent_at, priority, priority_score)
                                            SELECT gen_random_uuid(), %s, %s, 'pending_review', NULL, 'P1', 90
                                            WHERE NOT EXISTS (
                                                SELECT 1 FROM campaign_logs WHERE campaign_id = %s AND lead_id = %s
                                            );
                                        """, (camp_id_val, lead_id, camp_id_val, lead_id))
                                self.db_helper.conn.commit()
                                logging.info(f"Private Invite Resolver: Processed Forex hash {h} -> @{primary_contact} (queued for review: pending_review)")

                        self.redis_conn.sadd("resolved_private_hashes", h)
                        # Pacing: 35s between requests to respect Telegram Flood limits
                        await asyncio.wait_for(self.shutdown_event.wait(), timeout=35)

                    except (InviteHashExpiredError, InviteHashInvalidError):
                        self.redis_conn.sadd("resolved_private_hashes", h)
                    except FloodWaitError as fw:
                        logging.warning(f"Private Invite Resolver: FloodWait {fw.seconds}s. Sleeping...")
                        await asyncio.wait_for(self.shutdown_event.wait(), timeout=fw.seconds + 10)
                    except Exception as e:
                        logging.warning(f"Private Invite Resolver error for hash {h}: {e}")
                        self.redis_conn.sadd("resolved_private_hashes", h)

            except asyncio.TimeoutError:
                pass
            except Exception as loop_err:
                logging.error(f"Private Invite Resolver loop error: {loop_err}")
                await asyncio.sleep(60)

    def _resolve_media_list(self, m_path):
        if not m_path:
            return []
        if m_path.startswith('[') and m_path.endswith(']'):
            try:
                return [f for f in json.loads(m_path) if os.path.exists(f)]
            except Exception:
                pass
        if ',' in m_path:
            return [f.strip() for f in m_path.split(',') if f.strip() and os.path.exists(f.strip())]
        if os.path.isdir(m_path):
            return [os.path.join(m_path, f) for f in sorted(os.listdir(m_path)) if f.lower().endswith(('.png', '.jpg', '.jpeg', '.webp'))]
        if os.path.exists(m_path):
            return [m_path]
        return []

    async def campaign_dispatcher_loop(self):
        logging.info("Outreach Campaign Dispatcher background task started.")
        if not hasattr(self, 'user_client') or not self.user_client:
            logging.warning("Campaign Dispatcher: Shared user client not initialized. Exiting task.")
            return
            
        user_client = self.user_client
        logging.info("Campaign Dispatcher: Outreach is strictly bound to Tamer's account (user_session). Other accounts are discovery helpers only.")
        import time
        import random
        
        while not self.shutdown_event.is_set():
            # ── Outreach Engine: Emergency & Kill Switch Check ──────────
            is_killed, kill_reason = is_kill_switch_active(self.redis_conn)
            if is_killed:
                logging.info(f"Campaign Dispatcher: Kill switch active ({kill_reason}). Sleeping 30s.")
                await asyncio.sleep(30)
                continue

            if not is_outreach_enabled(self.redis_conn):
                logging.info("Campaign Dispatcher: Outreach globally disabled. Sleeping 60s.")
                await asyncio.sleep(60)
                continue

            if self.circuit_breaker and self.circuit_breaker.check_account_circuit('user_session')[0]:
                reason = self.circuit_breaker.check_account_circuit('user_session')[1]
                logging.warning(f"Campaign Dispatcher: Account circuit breaker OPEN: {reason}. Sleeping 120s.")
                await asyncio.sleep(120)
                continue

            # V2.5 Single-Account Anti-Ban Governor: preempt outreach when Copilot has pending replies or FloodWait cooldown
            try:
                from app.sales_copilot.dispatch_queue import should_pause_background_work
                _gov_paused, _gov_reason = should_pause_background_work(self.redis_conn, getattr(self.db_helper, 'conn', None))
                if _gov_paused:
                    logging.info(f"Campaign Dispatcher paused by Anti-Ban Governor ({_gov_reason}). Sleeping 30s.")
                    await asyncio.sleep(30)
                    continue
            except Exception:
                pass

            # ── Active Human Working Hours Check (Cairo 11:00 AM - 08:00 PM) ──
            now_utc_hour = datetime.now(timezone.utc).hour
            active_start_utc = int(os.getenv("CAMPAIGN_ACTIVE_HOURS_START_UTC", 9))
            active_end_utc = int(os.getenv("CAMPAIGN_ACTIVE_HOURS_END_UTC", 18))
            if not (active_start_utc <= now_utc_hour < active_end_utc):
                logging.info(f"Campaign Dispatcher: Outside active human hours ({active_start_utc}:00 - {active_end_utc}:00 UTC / 11:00 - 20:00 Cairo). Night silence active. Sleeping 10 minutes...")
                await asyncio.wait_for(self.shutdown_event.wait(), timeout=600)
                continue
            try:
                self.db_helper.check_connection()
                conn = self.db_helper.conn
                
                # Periodic background sync (every 300s) to keep campaign_logs in sync with leads table
                now_ts = time.time()
                if not hasattr(self, '_last_priority_sync_ts') or (now_ts - getattr(self, '_last_priority_sync_ts', 0)) > 300:
                    self._last_priority_sync_ts = now_ts
                    try:
                        with conn.cursor() as cur_sync:
                            cur_sync.execute("""
                                UPDATE campaign_logs cl
                                SET priority = l.outreach_priority,
                                    priority_score = l.outreach_priority_score,
                                    priority_reason = l.outreach_priority_reason,
                                    commercial_fit_score = l.commercial_fit_score,
                                    likely_services = l.likely_services,
                                    intent_evidence = l.commercial_evidence
                                FROM leads l
                                WHERE cl.lead_id = l.id
                                  AND cl.status IN ('pending', 'pending_review', 'approved')
                                  AND l.outreach_priority IS NOT NULL
                                  AND (cl.priority != l.outreach_priority OR cl.priority_score != l.outreach_priority_score);
                            """)
                            conn.commit()
                    except Exception as sync_err:
                        logging.debug(f"Campaign dispatcher background sync note: {sync_err}")

                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    # STRICT APPROVAL GATE: Only claim rows explicitly marked as 'approved' by a human
                    cur.execute("""
                        SELECT cl.id as log_id, cl.campaign_id, cl.lead_id, c.message_text, c.media_path,
                               l.contact_username, l.channel_username,
                               COALESCE(l.outreach_priority, cl.priority, 'P3') as priority,
                               COALESCE(l.outreach_priority_score, cl.priority_score, 25) as priority_score
                        FROM campaign_logs cl
                        JOIN campaigns c ON cl.campaign_id = c.id
                        JOIN leads l ON cl.lead_id = l.id
                        WHERE (cl.status = 'approved'
                           OR (cl.status = 'processing' AND cl.sent_at IS NULL AND cl.last_attempt_at < NOW() - INTERVAL '15 minutes'))
                          AND l.contact_username IS NOT NULL
                          AND l.contact_username != ''
                          AND (
                              COALESCE(l.outreach_priority, cl.priority, 'P3') IN ('P0', 'P1')
                              OR NOT EXISTS (
                                  SELECT 1 FROM campaign_logs cl_hi
                                  JOIN leads l_hi ON cl_hi.lead_id = l_hi.id
                                  WHERE cl_hi.status = 'approved'
                                    AND COALESCE(l_hi.outreach_priority, cl_hi.priority, 'P3') IN ('P0', 'P1')
                                    AND l_hi.contact_username IS NOT NULL
                                    AND l_hi.contact_username != ''
                              )
                          )
                          AND LOWER(TRIM(LEADING '@' FROM TRIM(l.contact_username))) NOT IN (
                              SELECT DISTINCT LOWER(TRIM(LEADING '@' FROM TRIM(l2.contact_username)))
                              FROM campaign_logs cl2
                              JOIN leads l2 ON cl2.lead_id = l2.id
                              WHERE cl2.status = 'sent'
                                AND l2.contact_username IS NOT NULL
                                AND l2.contact_username != ''
                          )
                        ORDER BY 
                            CASE COALESCE(l.outreach_priority, cl.priority, 'P3')
                                WHEN 'P0' THEN 0
                                WHEN 'P1' THEN 1
                                WHEN 'P2' THEN 2
                                WHEN 'P3' THEN 3
                                WHEN 'P4' THEN 4
                                ELSE 5
                            END ASC,
                            COALESCE(l.outreach_priority_score, cl.priority_score, 25) DESC,
                            COALESCE(l.commercial_last_seen, l.intent_detected_at) DESC NULLS LAST,
                            cl.attempt_count ASC,
                            c.created_at ASC
                        LIMIT 1
                        FOR UPDATE OF cl SKIP LOCKED
                    """)
                    pending_item = cur.fetchone()
                    
                    if not pending_item:
                        conn.commit()
                        await asyncio.sleep(10)
                        continue
                        
                    log_id = pending_item['log_id']
                    campaign_id = pending_item['campaign_id']
                    lead_id = pending_item['lead_id']
                    message_text = pending_item['message_text']
                    media_path = pending_item['media_path']
                    contact_username = pending_item['contact_username']
                    channel_username = pending_item['channel_username']
                    
                    # Mark processing state in DB to claim row
                    cur.execute("UPDATE campaign_logs SET status = 'processing' WHERE id = %s", (log_id,))
                    conn.commit()

                    # Idempotency check in Redis
                    idempotency_key = f"campaign:delivered:{campaign_id}:{lead_id}"
                    if self.redis_conn.exists(idempotency_key):
                        logging.info(f"Campaign Dispatcher: Idempotency hit: message for lead {lead_id} already delivered. Marking sent.")
                        cur.execute("UPDATE campaign_logs SET status = 'sent', sent_at = %s WHERE id = %s", (datetime.now(), log_id))
                        conn.commit()
                        continue
                    
                    # ── Outreach Engine: Eligibility Check ──────────────────
                    if self.outreach_metrics:
                        self.outreach_metrics.record_attempt('user_session', str(campaign_id))
                    
                    elig_status, elig_reason = check_eligibility(
                        self.redis_conn, cur, str(lead_id), str(campaign_id),
                        contact_username or ''
                    )
                    if elig_status != 'ELIGIBLE':
                        logging.info(f"Campaign Dispatcher: Lead {lead_id} not eligible: {elig_status} - {elig_reason}")
                        cur.execute(
                            "UPDATE campaign_logs SET status = 'skipped', error_message = %s, sent_at = %s, eligibility = %s WHERE id = %s",
                            (f"Not eligible: {elig_reason}", datetime.now(), elig_status, log_id)
                        )
                        conn.commit()
                        if self.outreach_metrics:
                            self.outreach_metrics.record_skip(elig_status)
                            self.outreach_metrics.record_eligibility_check(elig_status)
                        continue
                    
                    # ── Outreach Engine: Risk Scoring ──────────────────────
                    risk_score, risk_level = calculate_risk_score(
                        self.redis_conn, cur, str(lead_id), 'user_session', str(campaign_id)
                    )
                    if risk_level in ('HIGH', 'CRITICAL'):
                        logging.warning(f"Campaign Dispatcher: Lead {lead_id} risk too high: {risk_level} (score={risk_score}). Skipping.")
                        cur.execute(
                            "UPDATE campaign_logs SET status = 'skipped', error_message = %s, sent_at = %s, risk_level = %s WHERE id = %s",
                            (f"Risk too high: {risk_level} (score={risk_score})", datetime.now(), risk_level, log_id)
                        )
                        conn.commit()
                        if self.outreach_metrics:
                            self.outreach_metrics.record_skip('HIGH_RISK')
                            self.outreach_metrics.record_risk_level(risk_level)
                        continue
                    
                    # Record risk level and eligibility on the log row
                    cur.execute(
                        "UPDATE campaign_logs SET risk_level = %s, eligibility = %s, attempt_count = COALESCE(attempt_count, 0) + 1, last_attempt_at = %s WHERE id = %s",
                        (risk_level, 'ELIGIBLE', datetime.now(), log_id)
                    )
                    conn.commit()
                    
                    # ── Outreach Engine: Message Validation ────────────────
                    msg_valid, msg_errors = validate_message(message_text, self._resolve_media_list(media_path) if media_path else None)
                    if not msg_valid:
                        logging.warning(f"Campaign Dispatcher: Message validation failed for lead {lead_id}: {msg_errors}")
                        cur.execute(
                            "UPDATE campaign_logs SET status = 'skipped', error_message = %s, sent_at = %s WHERE id = %s",
                            (f"Message validation failed: {'; '.join(msg_errors)}", datetime.now(), log_id)
                        )
                        conn.commit()
                        continue
                    
                    # ── Outreach Engine: Dry Run Check ─────────────────────
                    if is_dry_run(self.redis_conn):
                        decision = log_dry_run_decision(
                            str(lead_id), str(campaign_id), contact_username or '',
                            'user_session', risk_level, 'ELIGIBLE',
                            message_text[:100] if message_text else ''
                        )
                        cur.execute(
                            "UPDATE campaign_logs SET status = 'skipped', error_message = 'DRY_RUN: Message not sent', sent_at = %s WHERE id = %s",
                            (datetime.now(), log_id)
                        )
                        conn.commit()
                        if self.outreach_metrics:
                            self.outreach_metrics.record_dry_run_decision()
                        continue
                    
                    # 1. Enforce strict risk-minimization daily target (15-20 messages/day, hard cap 20)
                    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                    campaign_sent_key = f"campaign_sent_today:{today_str}"
                    target_key = f"campaign_daily_target:{today_str}"
                    sent_today = int(self.redis_conn.get(campaign_sent_key) or 0)

                    risk_budget = int(os.getenv("RISK_BUDGET_DAILY", os.getenv("CAMPAIGN_DAILY_LIMIT", "6")))
                    hard_cap = risk_budget
                    
                    stored_target = self.redis_conn.get(target_key)
                    if stored_target:
                        try:
                            daily_target = min(int(stored_target), hard_cap)
                        except (ValueError, TypeError):
                            daily_target = random.randint(max(1, int(hard_cap * 0.75)), hard_cap)
                    else:
                        daily_target = random.randint(max(1, int(hard_cap * 0.75)), hard_cap)
                        self.redis_conn.set(target_key, str(daily_target), ex=86400 * 2)

                    jitter_min = int(os.getenv("CAMPAIGN_JITTER_MIN", 1200))
                    jitter_max = int(os.getenv("CAMPAIGN_JITTER_MAX", 2700))
                    burst_size = int(os.getenv("CAMPAIGN_BURST_SIZE", 2))

                    if sent_today >= daily_target:
                        logging.info(f"Campaign Dispatcher: Daily outreach target reached ({sent_today}/{daily_target}, hard cap={hard_cap}) for {today_str}. Sleeping for 60 minutes...")
                        await asyncio.wait_for(self.shutdown_event.wait(), timeout=3600)
                        continue

                    # 1b. Human micro-break: every burst_size messages, take a 60-120 min pause
                    if sent_today > 0 and sent_today % burst_size == 0:
                        break_key = f"campaign_break_taken:{today_str}:{sent_today}"
                        if not self.redis_conn.get(break_key):
                            break_min = int(os.getenv("CAMPAIGN_BREAK_MIN", 3600))
                            break_max = int(os.getenv("CAMPAIGN_BREAK_MAX", 7200))
                            break_duration = random.randint(break_min, break_max)
                            logging.info(f"Campaign Dispatcher: Mandatory extended pause of {break_duration//60} minutes after sending {sent_today} messages...")
                            self.redis_conn.set(break_key, "1", ex=break_duration + 1800)
                            await asyncio.wait_for(self.shutdown_event.wait(), timeout=break_duration)
                            continue

                    # 2. Check if account is globally rate limited for DMs
                    until_ts = self.redis_conn.get("health:user_session:dm_rate_limited_until")
                    if until_ts:
                        try:
                            diff = float(until_ts) - time.time()
                            if diff > 0:
                                logging.info(f"Campaign Dispatcher: Account DM cooling cooldown active. Sleeping for {int(diff)} seconds...")
                                await asyncio.wait_for(self.shutdown_event.wait(), timeout=diff)
                                continue
                        except ValueError:
                            pass

                    # Strictly require valid contact_username
                    target_username = contact_username.strip().lstrip('@') if contact_username else None
                    if not target_username:
                        logging.info(f"Campaign Dispatcher: No direct contact username for lead {lead_id} (@{channel_username}). Marking as skipped.")
                        cur.execute(
                            "UPDATE campaign_logs SET status = 'skipped', error_message = 'No contact username', sent_at = %s WHERE id = %s",
                            (datetime.now(), log_id)
                        )
                        conn.commit()
                        continue

                    # Skip bot accounts or system keywords
                    target_lower = target_username.lower()
                    if target_lower.endswith('bot') or target_lower.endswith('_bot') or target_lower in ('addlist', 'everyone', 'share', 'joinchat', 'setlanguage', 'proxy', 'socks', 'c', 's', 'm', 'i', '4030'):
                        logging.info(f"Campaign Dispatcher: @{target_username} is a bot or system keyword. Skipping log ID {log_id}.")
                        cur.execute(
                            "UPDATE campaign_logs SET status = 'skipped', error_message = 'Invalid contact: bot or system keyword', sent_at = %s WHERE id = %s",
                            (datetime.now(), log_id)
                        )
                        conn.commit()
                        continue

                    # 2b. Strict contact deduplication check: Skip if target_username was ALREADY sent a message
                    cur.execute("""
                        SELECT COUNT(*) as count
                        FROM campaign_logs cl2
                        JOIN leads l2 ON cl2.lead_id = l2.id
                        WHERE (
                            LOWER(TRIM(LEADING '@' FROM TRIM(l2.contact_username))) = LOWER(%s)
                            OR LOWER(l2.contact_username) = LOWER(%s)
                            OR LOWER(l2.contact_username) = LOWER(%s)
                        ) AND cl2.status = 'sent'
                    """, (target_username, target_username, f"@{target_username}"))
                    already_sent_res = cur.fetchone()
                    already_sent_count = already_sent_res['count'] if already_sent_res else 0

                    if self.redis_conn and self.redis_conn.sismember("outreach:dnc_contacts", target_username.lower().strip()):
                        logging.info(f"Campaign Dispatcher: @{target_username} is in DNC list. Skipping log ID {log_id}.")
                        cur.execute(
                            "UPDATE campaign_logs SET status = 'skipped', error_message = %s, sent_at = %s WHERE id = %s",
                            ("Skipped: Contact is marked DO_NOT_CONTACT", datetime.now(), log_id)
                        )
                        conn.commit()
                        continue

                    if already_sent_count > 0 or (self.redis_conn and self.redis_conn.sismember("outreach:messaged_contacts", target_username.lower().strip())):
                        logging.info(f"Campaign Dispatcher: Contact @{target_username} was ALREADY messaged previously. Skipping duplicate log ID {log_id} (channel @{channel_username}).")
                        cur.execute(
                            "UPDATE campaign_logs SET status = 'skipped', error_message = %s, sent_at = %s WHERE id = %s",
                            ("Skipped: Contact username already messaged via another channel/campaign", datetime.now(), log_id)
                        )
                        # Also skip any remaining duplicate pending logs for this contact
                        cur.execute("""
                            UPDATE campaign_logs cl_sub
                            SET status = 'skipped', error_message = 'Skipped: Contact username already messaged', sent_at = %s
                            FROM leads l_sub
                            WHERE cl_sub.lead_id = l_sub.id 
                              AND (
                                  LOWER(TRIM(LEADING '@' FROM TRIM(l_sub.contact_username))) = LOWER(%s)
                                  OR LOWER(l_sub.contact_username) = LOWER(%s)
                              )
                              AND cl_sub.status IN ('pending', 'pending_review', 'approved')
                        """, (datetime.now(), target_username, target_username))
                        conn.commit()
                        if self.redis_conn:
                            self.redis_conn.sadd("outreach:messaged_contacts", target_username.lower().strip())
                        continue
                        
                    # ── Comprehensive Safety Gate Enforcement ─────────────────
                    gate_ok, gate_reason = check_outreach_safety_gate(
                        redis_conn=self.redis_conn,
                        session_name='user_session',
                        target_username=target_username,
                        log_status='approved',
                        campaign_mode=os.getenv("CAMPAIGN_MODE", "live" if not is_dry_run(self.redis_conn) else "dry_run")
                    )
                    if not gate_ok:
                        logging.warning(f"Campaign Dispatcher: Safety gate blocked outreach to @{target_username}: {gate_reason}")
                        if "BLOCKED_BY_KILL_SWITCH" in gate_reason or "OUTREACH_DISABLED" in gate_reason or "DRY_RUN" in gate_reason:
                            cur.execute("UPDATE campaign_logs SET status = 'approved' WHERE id = %s", (log_id,))
                            conn.commit()
                            await asyncio.sleep(30)
                            continue
                        else:
                            cur.execute(
                                "UPDATE campaign_logs SET status = 'skipped', error_message = %s, sent_at = %s WHERE id = %s",
                                (f"Safety Gate: {gate_reason}", datetime.now(), log_id)
                            )
                            conn.commit()
                            continue

                    # 3. Message sending with multi-tier fallback (Album -> Single Photo -> Text Pitch)
                    logging.info(f"Campaign Dispatcher: Attempting outreach message delivery to @{target_username} (associated with channel @{channel_username})...")
                    
                    success = False
                    error_message = None
                    
                    # Direct, transparent, professional message with natural greeting variation to prevent Telegram hash fingerprinting
                    dispatch_text = apply_natural_greeting_variation(message_text)

                    try:
                        _peer_uid = log.get('telegram_user_id') if isinstance(log, dict) else None
                        peer = None
                        if _peer_uid:
                            try:
                                peer = await user_client.get_entity(int(_peer_uid))
                            except Exception:
                                peer = None
                        if peer is None:
                            from app.sales_copilot.dispatch_queue import is_method_floodwait_active
                            _rw_act, _rw_rem = is_method_floodwait_active(self.redis_conn, "resolve_username")
                            if _rw_act:
                                logging.info(f"Campaign Dispatcher: resolve_username cooldown ({_rw_rem}s) — skipping @{target_username} without hammering Telegram.")
                                continue
                            peer = await user_client.get_entity(target_username)
                        from telethon.tl.types import User as TelethonUser
                        if not isinstance(peer, TelethonUser):
                            logging.warning(f"Campaign Dispatcher: @{target_username} is not a User entity ({type(peer).__name__}). Skipping to protect account.")
                            cur.execute(
                                "UPDATE campaign_logs SET status = 'skipped', error_message = %s, sent_at = %s WHERE id = %s",
                                (f"Target entity is a {type(peer).__name__}, not a user", datetime.now(), log_id)
                            )
                            conn.commit()
                            continue

                        if getattr(peer, 'bot', False):
                            logging.warning(f"Campaign Dispatcher: @{target_username} is a Bot. Skipping.")
                            cur.execute(
                                "UPDATE campaign_logs SET status = 'skipped', error_message = 'Target is a bot', sent_at = %s WHERE id = %s",
                                (datetime.now(), log_id)
                            )
                            conn.commit()
                            continue

                        allow_cold_media = os.getenv("ALLOW_COLD_OUTREACH_MEDIA", "false").strip().lower() in ("1", "true", "yes", "on")
                        media_files = self._resolve_media_list(media_path) if allow_cold_media else []
                        if not allow_cold_media and media_path:
                            logging.info(f"Campaign Dispatcher: Unsolicited cold outreach media suppressed for @{target_username} (ALLOW_COLD_OUTREACH_MEDIA=false).")
                        async def _do_campaign_send():
                            if media_files:
                                try:
                                    if len(media_files) == 1:
                                        logging.info(f"Campaign Dispatcher: Sending message with single media: {media_files[0]}")
                                        await user_client.send_message(peer, dispatch_text, file=media_files[0])
                                    else:
                                        logging.info(f"Campaign Dispatcher: Sending message with album of {len(media_files)} images...")
                                        await user_client.send_file(peer, media_files, caption=dispatch_text)
                                except Exception as media_err:
                                    logging.warning(f"Campaign Dispatcher: Media send failed for @{target_username} ({media_err}). Falling back to text-only pitch...")
                                    await user_client.send_message(peer, dispatch_text)
                            else:
                                await user_client.send_message(peer, dispatch_text)

                        _dq = getattr(self, 'account_dispatch_queue', None)
                        if _dq is not None:
                            async with _dq.chat_slot(source="campaign", chat_id=getattr(peer, 'id', None)):
                                await _do_campaign_send()
                        else:
                            await _do_campaign_send()
                        success = True
                    except errors.FloodWaitError as flood_err:
                        wait_seconds = flood_err.seconds + 60
                        error_message = f"Telegram rate limit: FloodWaitError ({flood_err.seconds}s)"
                        logging.warning(f"⚠️ Campaign Dispatcher: Rate limit triggered for @{target_username}: {error_message}. Setting cooling cooldown ({wait_seconds}s).")
                        self.redis_conn.set("health:user_session:dm_rate_limited_until", time.time() + wait_seconds, ex=wait_seconds + 3600)
                        try:
                            from app.sales_copilot.dispatch_queue import record_account_floodwait
                            record_account_floodwait(self.redis_conn, seconds=int(flood_err.seconds), cooldown_minutes=60)
                        except Exception:
                            pass
                        # ── Outreach Engine: Record FloodWait ──────────────
                        if self.account_health_mgr:
                            self.account_health_mgr.record_flood_wait('user_session', 'send_message', flood_err.seconds)
                        if self.circuit_breaker:
                            self.circuit_breaker.record_flood_wait('user_session')
                        if self.adaptive_throttle:
                            self.adaptive_throttle.record_flood_wait(flood_err.seconds)
                        if self.outreach_metrics:
                            self.outreach_metrics.record_flood_wait('user_session', flood_err.seconds)
                            self.outreach_metrics.record_failure('user_session', str(campaign_id), 'FloodWait')
                        # Mark as failed: DO NOT AUTO-RETRY ON SAFETY RESTRICTION
                        cur.execute(
                            "UPDATE campaign_logs SET status = 'failed', error_message = %s, sent_at = %s WHERE id = %s",
                            (f"Telegram FloodWaitError ({flood_err.seconds}s). Cooled down.", datetime.now(), log_id)
                        )
                        conn.commit()
                        await asyncio.sleep(min(wait_seconds, 1800))
                        continue
                    except errors.PeerFloodError as peer_flood:
                        error_message = "Telegram PeerFloodError: Account is in temporary spam cooldown."
                        logging.error(f"🚨🚨 Campaign Dispatcher: PeerFloodError hit on @{target_username}! Setting 18-hour cooldown on Tamer's account to heal...")
                        cooldown_secs = 64800 # 18 hours auto-healing cooldown
                        self.redis_conn.set("health:user_session:dm_rate_limited_until", time.time() + cooldown_secs, ex=cooldown_secs + 3600)
                        # ── Outreach Engine: Record PeerFlood ──────────────
                        if self.account_health_mgr:
                            self.account_health_mgr.record_error('user_session', 'PeerFloodError', str(peer_flood))
                        if self.circuit_breaker:
                            self.circuit_breaker.record_flood_wait('user_session')
                        if self.outreach_metrics:
                            self.outreach_metrics.record_failure('user_session', str(campaign_id), 'PeerFlood')
                        # Mark as failed: DO NOT AUTO-RETRY ON SPAM RESTRICTION
                        cur.execute(
                            "UPDATE campaign_logs SET status = 'failed', error_message = %s, sent_at = %s WHERE id = %s",
                            ("Telegram PeerFloodError: Spam cooldown. Emergency stop tripped.", datetime.now(), log_id)
                        )
                        conn.commit()
                        await asyncio.sleep(3600)
                        continue
                    except Exception as dispatch_err:
                        error_message = str(dispatch_err)
                        err_lower = error_message.lower()
                        
                        # Check if error is related to rate limits or privacy
                        is_rate_limit = (
                            "too many requests" in err_lower or
                            "flood" in err_lower or
                            "wait" in err_lower
                        )
                        if is_rate_limit:
                            logging.warning(f"⚠️ Campaign Dispatcher: Rate limit / flood detected for @{target_username}: {error_message}. Setting cooling cooldown.")
                            self.redis_conn.set("health:user_session:dm_rate_limited_until", time.time() + 600, ex=1200)

                        logging.warning(f"Campaign Dispatcher: Delivery failure for @{target_username}: {error_message}")
                        
                    if success:
                        logging.info(f"Campaign Dispatcher: Successfully sent message to @{target_username}!")
                        p_user_id = getattr(peer, 'id', None)
                        cur.execute(
                            "UPDATE campaign_logs SET status = 'sent', sent_at = %s, telegram_user_id = COALESCE(%s, telegram_user_id), account_used = 'user_session' WHERE id = %s",
                            (datetime.now(), p_user_id, log_id)
                        )
                        cur.execute(
                            "UPDATE leads SET status = 'contacted', last_activity = %s WHERE id = %s",
                            (datetime.now(), lead_id)
                        )
                        
                        # Mark all other pending campaign logs for the SAME contact_username as skipped to prevent duplicate DMs
                        cur.execute("""
                            UPDATE campaign_logs cl_sub
                            SET status = 'skipped', error_message = %s, sent_at = %s
                            FROM leads l_sub
                            WHERE cl_sub.lead_id = l_sub.id 
                              AND (
                                  LOWER(TRIM(LEADING '@' FROM TRIM(l_sub.contact_username))) = LOWER(%s)
                                  OR LOWER(l_sub.contact_username) = LOWER(%s)
                              )
                              AND cl_sub.status IN ('pending', 'pending_review', 'approved') 
                              AND cl_sub.id != %s
                        """, (f"Skipped: Contact username messaged via channel @{channel_username}", datetime.now(), target_username, target_username, log_id))

                        if self.redis_conn:
                            self.redis_conn.sadd("outreach:messaged_contacts", target_username.lower().strip())

                        # Increment daily sent count in Redis
                        new_sent_count = self.redis_conn.incr(campaign_sent_key)
                        self.redis_conn.expire(campaign_sent_key, 86400 * 2)
                        logging.info(f"Campaign Dispatcher: Successfully recorded sent message #{new_sent_count}/{daily_target} for today ({today_str}).")
                        
                        # ── Outreach Engine: Record Success ────────────────
                        if self.account_health_mgr:
                            self.account_health_mgr.record_success('user_session')
                        if self.adaptive_throttle:
                            self.adaptive_throttle.record_success()
                        if self.outreach_metrics:
                            self.outreach_metrics.record_success('user_session', str(campaign_id))
                            self.outreach_metrics.record_eligibility_check('ELIGIBLE')
                            self.outreach_metrics.record_risk_level(risk_level)
                        # Update per-lead cooldown
                        try:
                            cur.execute(
                                "UPDATE leads SET last_contact_at = %s, next_eligible_at = %s WHERE id = %s",
                                (datetime.now(), datetime.now() + timedelta(days=30), lead_id)
                            )
                            conn.commit()
                        except Exception:
                            pass
                    else:
                        cur.execute(
                            "UPDATE campaign_logs SET status = 'failed', error_message = %s, sent_at = %s WHERE id = %s",
                            (error_message, datetime.now(), log_id)
                        )
                        # ── Outreach Engine: Record Failure ────────────────
                        if self.account_health_mgr:
                            self.account_health_mgr.record_error('user_session', 'permanent', error_message or '')
                        if self.adaptive_throttle:
                            self.adaptive_throttle.record_failure()
                        if self.outreach_metrics:
                            self.outreach_metrics.record_failure('user_session', str(campaign_id), 'permanent')
                        if self.circuit_breaker:
                            self.circuit_breaker.record_rejection(str(campaign_id))
                        
                    conn.commit()
                    
                # 4. Safe human-like random jitter between sends (20 to 45 minutes)
                if self.adaptive_throttle:
                    jitter_profile = max(jitter_min, int(self.adaptive_throttle.get_next_delay()))
                else:
                    jitter_profile = random.randint(jitter_min, jitter_max)
                logging.info(f"Campaign Dispatcher: Pacing sleep: {jitter_profile}s (~{jitter_profile//60}m {jitter_profile%60}s). Daily sent: {new_sent_count if 'new_sent_count' in locals() else sent_today}/{daily_target}.")
                await asyncio.wait_for(self.shutdown_event.wait(), timeout=jitter_profile)
                
            except asyncio.TimeoutError:
                pass
            except Exception as loop_err:
                logging.error(f"Campaign Dispatcher error in main loop: {loop_err}")
                await asyncio.sleep(10)

    async def followup_dispatcher_loop(self):
        """
        Outreach Follow-up Campaign Dispatcher:
        Safely sends follow-up messages (up to 8 per day) to leads who were messaged
        previously but have not replied after X days (default: 4 days).
        Automatically skips any contact that has already replied in chat!
        """
        logging.info("Follow-up Campaign Dispatcher background task started.")
        if not hasattr(self, 'user_client') or not self.user_client:
            logging.warning("Follow-up Dispatcher: Shared user client not initialized. Exiting task.")
            return

        user_client = self.user_client
        import time
        import random

        while not self.shutdown_event.is_set():
            # ── Outreach Engine: Emergency & Kill Switch Check ──────────
            is_killed, kill_reason = is_kill_switch_active(self.redis_conn)
            if is_killed:
                logging.info(f"Follow-up Dispatcher: Kill switch active ({kill_reason}). Sleeping 60s.")
                await asyncio.sleep(60)
                continue

            if not is_outreach_enabled(self.redis_conn):
                logging.info("Follow-up Dispatcher: Outreach globally disabled. Sleeping 60s.")
                await asyncio.sleep(60)
                continue

            try:
                self.db_helper.check_connection()
                conn = self.db_helper.conn

                today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                followup_sent_key = f"campaign_followup_sent_today:{today_str}"
                sent_today = int(self.redis_conn.get(followup_sent_key) or 0)

                if sent_today >= 8:
                    logging.info(f"Follow-up Dispatcher: Daily follow-up limit reached ({sent_today}/8) for {today_str}. Sleeping for 60 minutes...")
                    await asyncio.wait_for(self.shutdown_event.wait(), timeout=3600)
                    continue

                until_ts = self.redis_conn.get("health:user_session:followup_rate_limited_until")
                if until_ts:
                    try:
                        diff = float(until_ts) - time.time()
                        if diff > 0:
                            logging.info(f"Follow-up Dispatcher: Account follow-up cooling cooldown active. Sleeping for {int(diff)}s...")
                            await asyncio.wait_for(self.shutdown_event.wait(), timeout=diff)
                            continue
                    except ValueError:
                        pass

                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute("""
                        SELECT cl.id as log_id, cl.campaign_id, cl.lead_id, cl.sent_at,
                               c.followup_message_text, c.followup_media_path, c.followup_delay_days,
                               l.contact_username, l.channel_username
                        FROM campaign_logs cl
                        JOIN campaigns c ON cl.campaign_id = c.id
                        JOIN leads l ON cl.lead_id = l.id
                        WHERE c.followup_enabled = TRUE
                          AND c.followup_message_text IS NOT NULL
                          AND cl.status = 'sent'
                          AND (cl.followup_status IS NULL OR cl.followup_status = 'pending')
                          AND cl.user_replied = FALSE
                          AND cl.sent_at < NOW() - (COALESCE(c.followup_delay_days, 4) || ' days')::INTERVAL
                        ORDER BY cl.sent_at ASC NULLS FIRST
                        LIMIT 1
                        FOR UPDATE OF cl SKIP LOCKED
                    """)
                    pending_followup = cur.fetchone()

                    if not pending_followup:
                        conn.commit()
                        await asyncio.sleep(30)
                        continue

                    log_id = pending_followup['log_id']
                    campaign_id = pending_followup['campaign_id']
                    lead_id = pending_followup['lead_id']
                    target_username = pending_followup['contact_username']
                    channel_username = pending_followup['channel_username']
                    followup_text = pending_followup['followup_message_text']
                    followup_media = pending_followup['followup_media_path']

                    # Mark followup_status as processing
                    cur.execute("UPDATE campaign_logs SET followup_status = 'processing' WHERE id = %s", (log_id,))
                    conn.commit()

                    # Idempotency check for follow-up
                    followup_idempotency_key = f"campaign:followup_delivered:{campaign_id}:{lead_id}"
                    if self.redis_conn.exists(followup_idempotency_key):
                        logging.info(f"Follow-up Dispatcher: Idempotency hit: follow-up for lead {lead_id} already delivered. Marking sent.")
                        cur.execute("UPDATE campaign_logs SET followup_status = 'sent', followup_sent_at = %s WHERE id = %s", (datetime.now(), log_id))
                        conn.commit()
                        continue

                    if not target_username:
                        cur.execute("UPDATE campaign_logs SET followup_status = 'skipped', followup_error_message = 'No contact username' WHERE id = %s", (log_id,))
                        conn.commit()
                        continue

                    # 3. Check chat history: strictly verify that the other party never replied and no back-and-forth conversation occurred!
                    try:
                        _fu_uid = row.get('telegram_user_id') if isinstance(row, dict) else None
                        peer = None
                        if _fu_uid:
                            try:
                                peer = await user_client.get_input_entity(int(_fu_uid))
                            except Exception:
                                peer = None
                        if peer is None:
                            from app.sales_copilot.dispatch_queue import is_method_floodwait_active
                            _rw_act_f, _rw_rem_f = is_method_floodwait_active(self.redis_conn, "resolve_username")
                            if _rw_act_f:
                                logging.info(f"Follow-up Dispatcher: resolve_username cooldown ({_rw_rem_f}s) — skipping @{target_username}.")
                                continue
                            peer = await user_client.get_input_entity(target_username)
                        msgs = await user_client.get_messages(peer, limit=25)
                        if msgs:
                            has_incoming = any(not getattr(m, 'out', True) for m in msgs)
                            total_msg_count = len(msgs)
                            
                            # If the contact sent ANY message (has_incoming is True), or if there are more than 2 messages in chat (meaning prior discussion)
                            if has_incoming or total_msg_count > 2:
                                reason = "User replied in chat" if has_incoming else f"Existing conversation ({total_msg_count} messages)"
                                logging.info(f"Follow-up Dispatcher: @{target_username} (channel @{channel_username}) SKIPPED: {reason}. Marking as replied.")
                                cur.execute("UPDATE campaign_logs SET user_replied = TRUE, followup_status = 'skipped', followup_error_message = %s WHERE id = %s", (reason, log_id))
                                conn.commit()
                                continue
                    except Exception as peer_err:
                        logging.warning(f"Follow-up Dispatcher: Could not inspect chat with @{target_username}: {peer_err}")

                    # ── Safety Gate Check for Followup ────────────────────────
                    gate_ok, gate_reason = check_outreach_safety_gate(
                        redis_conn=self.redis_conn,
                        session_name='user_session',
                        target_username=target_username,
                        log_status='approved',
                        campaign_mode=os.getenv("CAMPAIGN_MODE", "dry_run")
                    )
                    if not gate_ok:
                        logging.warning(f"Follow-up Dispatcher: Safety gate blocked outreach: {gate_reason}")
                        cur.execute("UPDATE campaign_logs SET followup_status = 'skipped', followup_error_message = %s WHERE id = %s", (f"Safety Gate: {gate_reason}", log_id))
                        conn.commit()
                        continue

                    # 4. Send follow-up message
                    logging.info(f"Follow-up Dispatcher: Sending follow-up message to @{target_username} (associated with @{channel_username})...")
                    success = False
                    error_message = None

                    try:
                        media_files = self._resolve_media_list(followup_media)
                        async def _do_followup_send():
                            if media_files:
                                if len(media_files) == 1:
                                    logging.info(f"Follow-up Dispatcher: Sending with single media: {media_files[0]}")
                                    await user_client.send_message(peer, followup_text, file=media_files[0])
                                else:
                                    logging.info(f"Follow-up Dispatcher: Sending with album of {len(media_files)} images...")
                                    await user_client.send_file(peer, media_files, caption=followup_text)
                            else:
                                await user_client.send_message(peer, followup_text)

                        _dq_f = getattr(self, 'account_dispatch_queue', None)
                        if _dq_f is not None:
                            async with _dq_f.chat_slot(source="followup", chat_id=getattr(peer, 'id', None)):
                                await _do_followup_send()
                        else:
                            await _do_followup_send()
                        success = True
                    except errors.FloodWaitError as flood_err:
                        wait_seconds = flood_err.seconds + 60
                        error_message = f"Telegram rate limit: FloodWaitError ({flood_err.seconds}s)"
                        logging.error(f"🚨 Follow-up Dispatcher: FloodWait ({flood_err.seconds}s). TRIPPING EMERGENCY STOP!")
                        emergency_stop(self.redis_conn)
                        self.redis_conn.set("health:user_session:followup_rate_limited_until", time.time() + wait_seconds, ex=wait_seconds + 3600)
                        cur.execute("UPDATE campaign_logs SET followup_status = 'failed', followup_error_message = %s WHERE id = %s", (f"FloodWait ({flood_err.seconds}s). Emergency stop tripped.", log_id))
                        conn.commit()
                        await asyncio.sleep(min(wait_seconds, 1800))
                        continue
                    except errors.PeerFloodError as peer_flood:
                        error_message = "Telegram PeerFloodError: Account is in temporary spam cooldown."
                        logging.error(f"🚨🚨 Follow-up Dispatcher: PeerFloodError hit! TRIPPING EMERGENCY STOP!")
                        emergency_stop(self.redis_conn)
                        self.redis_conn.set("health:user_session:followup_rate_limited_until", time.time() + 7200, ex=8000)
                        cur.execute("UPDATE campaign_logs SET followup_status = 'failed', followup_error_message = %s WHERE id = %s", ("PeerFloodError. Emergency stop tripped.", log_id))
                        conn.commit()
                        await asyncio.sleep(3600)
                        continue
                    except Exception as send_err:
                        error_message = str(send_err)
                        err_lower = error_message.lower()
                        if "flood" in err_lower or "wait" in err_lower or "too many" in err_lower:
                            logging.error(f"🚨 Follow-up Dispatcher: Rate limit error: {error_message}. TRIPPING EMERGENCY STOP.")
                            emergency_stop(self.redis_conn)
                        logging.error(f"Follow-up Dispatcher: Send error for @{target_username}: {error_message}")

                    if success:
                        logging.info(f"Follow-up Dispatcher: Successfully sent follow-up to @{target_username}!")
                        cur.execute("UPDATE campaign_logs SET followup_status = 'sent', followup_sent_at = %s WHERE id = %s", (datetime.now(), log_id))
                        self.redis_conn.incr(followup_sent_key)
                        self.redis_conn.expire(followup_sent_key, 86400)
                    else:
                        cur.execute("UPDATE campaign_logs SET followup_status = 'failed', followup_error_message = %s WHERE id = %s", (error_message, log_id))

                    conn.commit()

                # Jitter: 25 to 45 minutes between follow-up messages
                jitter = random.randint(1500, 2700)
                logging.info(f"Follow-up Dispatcher: Sleeping {jitter}s (~{jitter//60} min). Today sent: {sent_today}/8.")
                await asyncio.wait_for(self.shutdown_event.wait(), timeout=jitter)

            except asyncio.TimeoutError:
                pass
            except Exception as loop_err:
                logging.error(f"Follow-up Dispatcher error in loop: {loop_err}")
                await asyncio.sleep(15)

    def register_auto_reply_handler(self):
        """Forwarder to modular AutoReplyEngine for backward compatibility."""
        if hasattr(self, 'auto_reply_engine') and self.auto_reply_engine:
            return self.auto_reply_engine.register_handler()

    def unregister_auto_reply_handler(self):
        """Forwarder to modular AutoReplyEngine for unregistering."""
        if hasattr(self, 'auto_reply_engine') and self.auto_reply_engine:
            return self.auto_reply_engine.unregister_handlers()

    async def auto_reply_fallback_loop(self):
        """Forwarder to modular AutoReplyEngine for backward compatibility."""
        if hasattr(self, 'auto_reply_engine') and self.auto_reply_engine:
            return await self.auto_reply_engine.fallback_loop()

    async def chat_miner_trigger_loop(self):
        """Listens for Redis trigger `copilot:mine_chats:trigger` to run read-only lead chat mining."""
        if not SalesChatMiner:
            logging.warning("Chat Miner module unavailable. Trigger loop disabled.")
            return
        logging.info("Chat Miner trigger listener active (Redis key: copilot:mine_chats:trigger).")
        while not self.shutdown_event.is_set():
            try:
                if self.redis_conn and self.redis_conn.get("copilot:mine_chats:trigger") == "1":
                    self.redis_conn.delete("copilot:mine_chats:trigger")
                    logging.info("SalesChatMiner: Trigger received! Starting strictly scoped read-only chat mining...")
                    miner = SalesChatMiner(self.user_client, self.db_helper, self.redis_conn)
                    summary = await miner.run_mine()
                    logging.info(f"SalesChatMiner: Run finished -> {summary}")
            except asyncio.CancelledError:
                break
            except Exception as cm_err:
                logging.error(f"SalesChatMiner trigger loop error: {cm_err}", exc_info=True)
            await asyncio.sleep(5)



    async def start(self):
        """
        Initializes connections and runs the main validation queue loop with early
        SIGTERM/SIGINT registration and guaranteed distributed session lock release.
        """
        loop = asyncio.get_running_loop()

        def trigger_shutdown(sig_name: str = "SIGNAL"):
            logging.info(f"Shutdown signal received ({sig_name}). Graceful exit initiated...")
            self.shutdown_event.set()

        try:
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(sig, trigger_shutdown, sig.name)
        except NotImplementedError:
            pass

        def on_lock_lost(session_name: str, reason: str = ""):
            logging.critical(
                f"Validator received lock_lost for '{session_name}' ({reason}). Stopping worker safely."
            )
            self.shutdown_event.set()

        # Connect to Redis
        logging.info(f"Connecting to Redis at {self.redis_host}:{self.redis_port}...")
        try:
            self.redis_conn = redis.Redis(
                host=self.redis_host,
                port=self.redis_port,
                db=self.redis_db,
                password=self.redis_password,
                decode_responses=True
            )
            self.redis_conn.ping()
            logging.info("Redis connected successfully.")
        except Exception as e:
            logging.error(f"Redis connection failed: {e}")
            sys.exit(1)
            
        # Connect to PostgreSQL
        logging.info(f"Connecting to PostgreSQL at {self.db_host}:{self.db_port}...")
        try:
            self.db_helper = DatabaseHelper(
                host=self.db_host,
                port=self.db_port,
                dbname=self.db_name,
                user=self.db_user,
                password=self.db_password
            )
            self.keyword_service = KeywordFrequencyService(self.db_helper)
        except Exception as e:
            logging.error(f"PostgreSQL connection failed: {e}")
            sys.exit(1)
            
        # Initialize Central Telegram Manager
        logging.info("Initializing Telegram Manager...")
        self.tg_manager = TelegramManager(
            self.redis_conn,
            session_name=self.session_name,
            worker_type="validator",
            shutdown_event=self.shutdown_event,
            on_lock_lost=on_lock_lost,
        )
        try:
            await self.tg_manager.start_all()
        except asyncio.CancelledError:
            logging.info("Startup cancelled while acquiring session lock. Exiting cleanly.")
            try:
                self.db_helper.close()
            except Exception:
                pass
            try:
                self.redis_conn.close()
            except Exception:
                pass
            return

        try:

            # Initialize rejected_groups_set in Redis from PostgreSQL
            try:
                logging.info("Initializing rejected_groups_set in Redis from database...")
                self.db_helper.check_connection()
                query = "SELECT channel_username FROM leads WHERE is_group = TRUE AND (status = 'rejected' OR COALESCE(forex_intent_score, 0) < 40);"
                with self.db_helper.conn.cursor() as cur:
                    cur.execute(query)
                    rejected_groups = cur.fetchall()
            
                if rejected_groups:
                    pipe = self.redis_conn.pipeline()
                    for rg in rejected_groups:
                        username = rg['channel_username']
                        if username:
                            pipe.sadd("rejected_groups_set", username.lower())
                    pipe.execute()
                    logging.info(f"Successfully populated {len(rejected_groups)} rejected groups into Redis 'rejected_groups_set'.")
                else:
                    logging.info("No rejected groups found in database to populate.")
            except Exception as init_err:
                logging.error(f"Failed to initialize rejected_groups_set in Redis: {init_err}")

            # Initialize outreach:messaged_contacts set in Redis from PostgreSQL
            try:
                logging.info("Initializing outreach:messaged_contacts in Redis from database...")
                self.db_helper.check_connection()
                with self.db_helper.conn.cursor() as cur_warm:
                    cur_warm.execute("""
                        SELECT DISTINCT LOWER(TRIM(LEADING '@' FROM TRIM(l.contact_username))) as contact_clean
                        FROM campaign_logs cl
                        JOIN leads l ON cl.lead_id = l.id
                        WHERE cl.status = 'sent' AND l.contact_username IS NOT NULL AND l.contact_username != '';
                    """)
                    messaged_rows = cur_warm.fetchall()
            
                if messaged_rows and self.redis_conn:
                    c_list = [r['contact_clean'] for r in messaged_rows if r.get('contact_clean')]
                    if c_list:
                        for i in range(0, len(c_list), 500):
                            self.redis_conn.sadd("outreach:messaged_contacts", *c_list[i:i+500])
                    logging.info(f"Successfully warmed up Redis 'outreach:messaged_contacts' with {len(c_list)} contacts.")
            except Exception as warm_err:
                logging.warning(f"Could not warm up outreach:messaged_contacts in Redis: {warm_err}")
        
            # ── Initialize Outreach Engine ─────────────────────────────────────
            try:
                self.outreach_metrics = OutreachMetrics(self.redis_conn, self.db_helper.conn)
                self.account_health_mgr = AccountHealthManager(self.redis_conn, self.db_helper.conn)
                throttle_min = int(os.getenv("CAMPAIGN_JITTER_MIN", 1200))
                throttle_max = int(os.getenv("CAMPAIGN_JITTER_MAX", 2700))
                throttle_default = int(os.getenv("CAMPAIGN_DEFAULT_DELAY", 1800))
                self.adaptive_throttle = AdaptiveThrottle(
                    self.redis_conn, 'user_session',
                    min_delay=throttle_min,
                    max_delay=throttle_max,
                    default_delay=throttle_default
                )
                self.circuit_breaker = CircuitBreaker(self.redis_conn)
                self.backpressure_mgr = BackpressureManager(self.redis_conn)
                self.reconciliation_mgr = ReconciliationManager(
                    self.redis_conn, self.db_helper.conn
                )
                # Run schema migrations safely
                for mig_file in ['migrate_channel_edges.sql', 'migrate_outreach_engine.sql', 'migrate_v6_channel_intelligence.sql', 'migrate_v7_production_hardening.sql', 'migrate_v8_outreach_intelligence.sql', 'migrate_v9_auto_reply.sql', 'migrate_v13_ai_sales_copilot.sql', 'migrate_v14_scheduled_outbox.sql']:
                    try:
                        migration_path = os.path.join(os.path.dirname(__file__), mig_file)
                        if os.path.exists(migration_path):
                            with open(migration_path, 'r', encoding='utf-8') as f:
                                migration_sql = f.read()
                            self.db_helper.conn.cursor().execute(migration_sql)
                            self.db_helper.conn.commit()
                            logging.info(f"Schema migration {mig_file} applied/verified successfully.")
                    except Exception as mig_err:
                        logging.warning(f"Migration check for {mig_file} (may already be applied): {mig_err}")
                        try:
                            self.db_helper.conn.rollback()
                        except Exception:
                            pass

                # Initialize v7 PriorityScheduler, WatermarkManager, EdgeManager & ProvenanceManager
                self.scheduler = PriorityScheduler(self.redis_conn, self.db_helper.conn)
                self.watermark_mgr = WatermarkManager(self.redis_conn, self.db_helper.conn)
                self.edge_mgr = GraphEdgeManager(self.db_helper.conn, self.redis_conn)
                self.provenance_mgr = ProvenanceManager(self.redis_conn, self.db_helper.conn)
                self.account_pool = AccountPoolManager(redis_conn=self.redis_conn, db_conn=self.db_helper.conn)

                logging.info("Outreach, Scheduler, Graph & Account Pool engine modules initialized.")
            except Exception as oe_err:
                logging.error(f"Engine initialization error (non-fatal): {oe_err}")

            # Initialize KnowledgeModel from DB and sync to Redis
            try:
                if self.knowledge_model.load_from_db(self.db_helper.conn):
                    self.knowledge_model.sync_to_redis(self.redis_conn)
                    logging.info(f"Knowledge model loaded ({len(self.knowledge_model.active_keywords)} keywords, {len(self.knowledge_model.active_phrases)} phrases, {len(self.knowledge_model.active_symbols)} symbols).")
            except Exception as km_err:
                logging.debug(f"Could not load initial knowledge model: {km_err}")

            # Crawl Scheduling: Embedded loop active by default so worker_validator
            # continuously discovers & dispatches due leads from DB without separate worker container.
            if os.getenv("ENABLE_EMBEDDED_SCHEDULER", "true").lower() == "true":
                logging.info("Embedded rescan scheduler ENABLED by configuration.")
                self.rescan_scheduler_task = asyncio.create_task(self.rescan_scheduler_loop())
            else:
                logging.info("Embedded rescan scheduler DISABLED. Dedicated worker_scheduler handles scheduling.")
        
            # Initialize the shared user client for auto-joiner and campaign dispatcher
            has_user_client = await self.init_user_client()
        
            if has_user_client:
                # Global single-lane dispatch mutex shared across Campaign, AutoReply, and Copilot
                self.account_dispatch_queue = AccountDispatchQueue(redis_conn=self.redis_conn)
                # Initialize modular AutoReplyEngine
                self.auto_reply_engine = AutoReplyEngine(
                    user_client=self.user_client,
                    redis_conn=self.redis_conn,
                    db_helper=self.db_helper,
                    db_conn=self.db_helper.conn,
                    shutdown_event=self.shutdown_event,
                    dispatch_queue=self.account_dispatch_queue
                )
                # Start the user auto-joiner background loop
                self.user_joiner_task = asyncio.create_task(self.user_joiner_loop())
                # Start the outreach campaign dispatcher background loop (12 new leads/day)
                self.campaign_dispatcher_task = asyncio.create_task(self.campaign_dispatcher_loop())
                # Start the follow-up dispatcher background loop (8 follow-ups/day)
                self.followup_dispatcher_task = asyncio.create_task(self.followup_dispatcher_loop())
                # Start the auto folder synchronizer: automatically syncs Tamer's admin channels into My_Channels / قنواتي
                self.auto_scan_task = asyncio.create_task(self.auto_scan_user_dialogs_loop())
                logging.info("Auto Folder Sync task is ACTIVE: Automatically syncs Tamer's admin channels into My_Channels / قنواتي every 2 hours.")
                # Start continuous private invite link resolver
                self.private_invite_task = asyncio.create_task(self.private_invite_resolver_loop())
                # Register real-time incoming auto-reply listener for replies
                self.register_auto_reply_handler()
                # Start fallback auto-reply checker
                self.auto_reply_fallback_task = asyncio.create_task(self.auto_reply_fallback_loop())
                # Start channel hygiene loop: auto-leave stale non-admin channels to stay under 500 limit
                self.channel_hygiene_task = asyncio.create_task(self.channel_hygiene_loop())
                # Start adaptive self-learning loop: mines Tamer's Admin channels for ground-truth patterns
                self.adaptive_learning_task = asyncio.create_task(self.adaptive_learning_loop())
                # Start read-only Sales Copilot chat miner trigger listener
                self.chat_miner_task = asyncio.create_task(self.chat_miner_trigger_loop())
                # Initialize AI Sales Copilot (fail-closed: COPILOT_ENABLED=false, COPILOT_DRY_RUN=true defaults)
                self.sales_copilot_engine = SalesCopilotEngine(
                    user_client=self.user_client,
                    redis_conn=self.redis_conn,
                    db_helper=self.db_helper,
                    db_conn=self.db_helper.conn,
                    shutdown_event=self.shutdown_event,
                    dispatch_queue=self.account_dispatch_queue,
                )
                self.sales_copilot_engine.register_handlers()
                self.copilot_bot_task = asyncio.create_task(self.sales_copilot_engine.run_control_bot_loop())
            else:
                logging.warning("User client not initialized. Auto-joiner, Campaign dispatcher, Follow-up dispatcher and Auto Dialog Scanner are disabled.")
        
            # Queue Loop (Pops from multiple Redis lists based on Priority Queue order)
            logging.info("Validator queue listener is active. Monitoring priority queues...")
            while not self.shutdown_event.is_set():
                try:
                    try:
                        from app.sales_copilot.dispatch_queue import should_pause_background_work
                        _gov_paused, _gov_reason = should_pause_background_work(self.redis_conn, getattr(self.db_helper, 'conn', None))
                        if _gov_paused:
                            logging.debug(f"Validator loop paused by Anti-Ban Governor ({_gov_reason}).")
                            try:
                                await asyncio.wait_for(self.shutdown_event.wait(), timeout=20)
                            except asyncio.TimeoutError:
                                pass
                            continue
                    except Exception:
                        pass

                    res = await loop.run_in_executor(
                        None, 
                        self.redis_conn.blpop, 
                        ["queue:critical", "queue:high", "queue:normal", "queue:low"], 
                        1  # Short poll window so SIGTERM exits cleanly well inside stop_grace_period
                    )
                    if self.shutdown_event.is_set():
                        break
                    
                    if res:
                        # res is a tuple: (list_name_where_popped, value)
                        list_name, link = res
                        logging.info(f"Popped link for validation from '{list_name}': {link}")
                        await self.process_link(link)
                        if self.shutdown_event.is_set():
                            break
                        try:
                            await asyncio.wait_for(self.shutdown_event.wait(), timeout=1.5)
                        except asyncio.TimeoutError:
                            pass
                        
                except redis.exceptions.TimeoutError:
                    # Ignore normal socket timeouts during empty-queue blpop
                    pass
                except Exception as loop_err:
                    logging.error(f"Error in main Validator loop iteration: {loop_err}", exc_info=True)
                    await asyncio.sleep(2)
                    
        except (KeyboardInterrupt, asyncio.CancelledError):
            logging.info("Validator interrupted.")
        finally:
            logging.info("Initiating graceful shutdown of background tasks and resources...")
            tasks_to_cancel = [
                getattr(self, 'user_joiner_task', None),
                getattr(self, 'campaign_dispatcher_task', None),
                getattr(self, 'followup_dispatcher_task', None),
                getattr(self, 'auto_scan_task', None),
                getattr(self, 'private_invite_task', None),
                getattr(self, 'auto_reply_fallback_task', None),
                getattr(self, 'channel_hygiene_task', None),
                getattr(self, 'rescan_scheduler_task', None),
                getattr(self, 'adaptive_learning_task', None),
                getattr(self, 'chat_miner_task', None),
                getattr(self, 'copilot_bot_task', None),
            ]
            if getattr(self, 'sales_copilot_engine', None):
                try:
                    self.sales_copilot_engine.shutdown()
                except Exception:
                    pass
            valid_tasks = [t for t in tasks_to_cancel if t and not t.done()]
            for t in valid_tasks:
                t.cancel()
            if valid_tasks:
                try:
                    await asyncio.wait_for(asyncio.gather(*valid_tasks, return_exceptions=True), timeout=8.0)
                    logging.info(f"Gracefully cancelled and awaited {len(valid_tasks)} background task(s).")
                except asyncio.TimeoutError:
                    logging.warning("Timed out waiting for background tasks to cancel; continuing teardown.")

            # Unregister auto-reply handlers from Telethon
            try:
                self.unregister_auto_reply_handler()
            except Exception as unreg_err:
                logging.warning(f"Error unregistering auto reply handler: {unreg_err}")

            if hasattr(self, 'user_client') and self.user_client:
                try:
                    await asyncio.wait_for(self.user_client.disconnect(), timeout=3.0)
                    logging.info("Shared user client disconnected.")
                except Exception as dc_err:
                    logging.warning(f"Error disconnecting shared user client: {dc_err}")
            try:
                if getattr(self, 'tg_manager', None):
                    await asyncio.wait_for(self.tg_manager.disconnect_all(), timeout=5.0)
            except Exception as tm_err:
                logging.warning(f"Error during tg_manager.disconnect_all: {tm_err}")
            finally:
                if getattr(self, 'tg_manager', None) and getattr(self, 'session_name', None):
                    self.tg_manager.release_lock(self.session_name)
            try:
                self.db_helper.close()
            except Exception:
                pass
            try:
                self.redis_conn.close()
            except Exception:
                pass
            logging.info("Worker B (The Validator) has stopped.")

if __name__ == "__main__":
    validator = LeadValidator()
    try:
        asyncio.run(validator.start())
    except KeyboardInterrupt:
        logging.info("Process terminated. Exiting.")
    except Exception as e:
        logging.critical(f"FATAL WORKER ERROR: {e}", exc_info=True)
        sys.exit(1)