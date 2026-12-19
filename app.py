import os
import subprocess
import sys
import tempfile
import threading
import textwrap
from datetime import datetime
from pathlib import Path

import edge_tts
import imageio.v2 as imageio
import imageio_ffmpeg
import numpy as np
import pandas_market_calendars as mcal
import yfinance as yf
from flask import Flask, redirect, render_template_string, request, session
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from PIL import Image, ImageDraw, ImageFont
from werkzeug.middleware.proxy_fix import ProxyFix

import json
from urllib.request import urlopen

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "change-this-in-railway")

JOB_LOCK = threading.Lock()
JOB_STATUS = {
    "running": False,
    "report_type": None,
    "message": "No video job is running.",
    "video_id": None,
}



MARKETS = {"S&P 500": "^GSPC", "Dow Jones": "^DJI", "Nasdaq": "^IXIC"}
YOUTUBE_SCOPE = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly"
]
DEFAULT_BASE_URL = "https://stock-market-youtube-bot-production-42e0.up.railway.app"
APP_BASE_URL = os.environ.get("APP_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
REDIRECT_URI = f"{APP_BASE_URL}/oauth2callback"

def get_nyc_weather():
    """Get current New York City weather for the video presentation."""
    url = (
        "https://api.open-meteo.com/v1/forecast"
        "?latitude=40.7128&longitude=-74.0060"
        "&current=temperature_2m,precipitation,weather_code,wind_speed_10m"
        "&temperature_unit=fahrenheit"
        "&timezone=America%2FNew_York"
    )

    try:
        with urlopen(url, timeout=8) as response:
            data = json.loads(response.read().decode("utf-8"))

        current = data["current"]
        code = current["weather_code"]

        if code == 0:
            condition, mood = "clear", "upbeat"
        elif code in (1, 2, 3):
            condition, mood = "cloudy", "calm"
        elif code in (45, 48):
            condition, mood = "foggy", "measured"
        elif code in (95, 96, 99):
            condition, mood = "thunderstorms", "serious"
        elif code in (71, 73, 75, 77, 85, 86):
            condition, mood = "snowy", "calm"
        elif code in (51, 53, 55, 56, 57, 61, 63, 65,
                      66, 67, 80, 81, 82):
            condition, mood = "rainy", "calm"
        else:
            condition, mood = "mixed conditions", "neutral"

        return {
            "condition": condition,
            "temperature_f": current["temperature_2m"],
            "precipitation": current["precipitation"],
            "wind_speed": current["wind_speed_10m"],
            "mood": mood,
        }

    except Exception as exc:
        print(f"NYC weather unavailable: {exc}")
        return {
            "condition": "unavailable",
            "temperature_f": None,
            "precipitation": None,
            "wind_speed": None,
            "mood": "neutral",
        }


def get_market_data():
    results = []
    for name, symbol in MARKETS.items():
        try:
            history = yf.download(symbol, period="5d", interval="1d", progress=False,
                                  auto_adjust=False, multi_level_index=False)
            if len(history) < 2:
                results.append({"name": name, "error": "Market data is not available yet."})
                continue
            close_prices = history["Close"].dropna()
            latest_close = float(close_prices.iloc[-1])
            previous_close = float(close_prices.iloc[-2])
            change = latest_close - previous_close
            percent_change = (change / previous_close) * 100
            results.append({"name": name, "price": latest_close, "change": change,
                            "percent": percent_change,
                            "color": "#37a31b" if change >= 0 else "#ff332b"})
        except Exception as exc:
            results.append({"name": name, "error": str(exc)})
    return results


SECTOR_ETFS = {
    "Technology": "XLK",
    "Financials": "XLF",
    "Energy": "XLE",
    "Health Care": "XLV",
    "Consumer Discretionary": "XLY",
    "Consumer Staples": "XLP",
    "Industrials": "XLI",
    "Materials": "XLB",
    "Utilities": "XLU",
    "Real Estate": "XLRE",
    "Communication Services": "XLC",
}


def get_sector_data():
    sectors = []
    for name, symbol in SECTOR_ETFS.items():
        try:
            history = yf.download(
                symbol,
                period="5d",
                interval="1d",
                progress=False,
                auto_adjust=False,
                multi_level_index=False,
            )
            close_prices = history["Close"].dropna()
            if len(close_prices) < 2:
                sectors.append({"name": name, "error": "Sector data unavailable"})
                continue

            latest_close = float(close_prices.iloc[-1])
            previous_close = float(close_prices.iloc[-2])
            change = latest_close - previous_close
            percent_change = (change / previous_close) * 100

            sectors.append({
                "name": name,
                "symbol": symbol,
                "price": latest_close,
                "change": change,
                "percent": percent_change,
            })
        except Exception as exc:
            sectors.append({"name": name, "error": str(exc)})
    return sectors


MOVER_WATCHLIST = {
    "Apple": "AAPL",
    "Microsoft": "MSFT",
    "Nvidia": "NVDA",
    "Amazon": "AMZN",
    "Meta": "META",
    "Alphabet": "GOOGL",
    "Tesla": "TSLA",
    "JPMorgan": "JPM",
    "Walmart": "WMT",
    "Broadcom": "AVGO",
    "Eli Lilly": "LLY",
    "Exxon Mobil": "XOM",
}


def get_stock_movers():
    """Return leading gainers and laggards from a liquid large-cap watchlist."""
    movers = []

    try:
        tickers = list(MOVER_WATCHLIST.values())
        history = yf.download(
            tickers,
            period="5d",
            interval="1d",
            progress=False,
            auto_adjust=False,
            group_by="ticker",
            threads=True,
        )

        for name, symbol in MOVER_WATCHLIST.items():
            try:
                if len(tickers) == 1:
                    close_prices = history["Close"].dropna()
                else:
                    close_prices = history[symbol]["Close"].dropna()

                if len(close_prices) < 2:
                    continue

                latest_close = float(close_prices.iloc[-1])
                previous_close = float(close_prices.iloc[-2])
                change = latest_close - previous_close
                percent_change = (change / previous_close) * 100

                movers.append({
                    "name": name,
                    "symbol": symbol,
                    "price": latest_close,
                    "change": change,
                    "percent": percent_change,
                })
            except Exception as exc:
                print(f"Mover data failed for {symbol}: {exc}")
    except Exception as exc:
        print(f"Stock mover batch download failed: {exc}")

    gainers = sorted(movers, key=lambda m: m["percent"], reverse=True)[:3]
    laggards = sorted(movers, key=lambda m: m["percent"])[:3]
    return gainers, laggards


def get_market_news(limit=5):
    """Fetch a small set of current market headlines from yfinance Search."""
    stories = []
    seen = set()
    queries = ["stock market", "S&P 500", "Nasdaq"]

    for query in queries:
        if len(stories) >= limit:
            break
        try:
            results = yf.Search(
                query,
                max_results=0,
                news_count=limit,
                lists_count=0,
                include_cb=False,
                include_nav_links=False,
                include_research=False,
                raise_errors=False,
            ).news or []

            for item in results:
                if not isinstance(item, dict):
                    continue

                content = item.get("content", item)
                if not isinstance(content, dict):
                    continue

                title = content.get("title") or content.get("headline") or item.get("title")
                provider = content.get("provider", {})
                publisher = (
                    provider.get("displayName")
                    if isinstance(provider, dict)
                    else None
                ) or content.get("publisher") or item.get("publisher") or "Market news"

                if not title:
                    continue

                title = " ".join(str(title).split())
                key = title.lower()
                if key in seen:
                    continue

                seen.add(key)
                stories.append({
                    "title": title,
                    "publisher": str(publisher),
                })

                if len(stories) >= limit:
                    break
        except Exception as exc:
            print(f"Market news query failed for {query}: {exc}")

    return stories


def client_config():
    client_id = os.environ.get("YOUTUBE_CLIENT_ID")
    client_secret = os.environ.get("YOUTUBE_CLIENT_SECRET")
    if not client_id or not client_secret:
        raise RuntimeError("YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET are missing in Railway.")
    return {"web": {"client_id": client_id, "client_secret": client_secret,
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "redirect_uris": [REDIRECT_URI]}}


def credentials_from_environment():
    refresh_token = os.environ.get("YOUTUBE_REFRESH_TOKEN")
    client_id = os.environ.get("YOUTUBE_CLIENT_ID")
    client_secret = os.environ.get("YOUTUBE_CLIENT_SECRET")
    if not refresh_token or not client_id or not client_secret:
        return None
    credentials = Credentials(token=None, refresh_token=refresh_token,
                              token_uri="https://oauth2.googleapis.com/token",
                              client_id=client_id, client_secret=client_secret,
                              scopes=YOUTUBE_SCOPE)
    credentials.refresh(Request())
    return credentials


def youtube_service():
    credentials = credentials_from_environment()
    if credentials is None:
        raise RuntimeError("YouTube is not fully connected. Open /authorize, then add the displayed refresh token to Railway as YOUTUBE_REFRESH_TOKEN.")
    return build("youtube", "v3", credentials=credentials, cache_discovery=False)


def load_font(size):
    for candidate in ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                      "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]:
        if Path(candidate).exists():
            return ImageFont.truetype(candidate, size)
    return ImageFont.load_default()


def make_market_video(report_type, markets):
    width, height, fps = 1280, 720, 6
    sectors = get_sector_data()
    news_stories = get_market_news(limit=5)
    top_gainers, top_laggards = get_stock_movers()

    valid_markets = [m for m in markets if "error" not in m]
    valid_sectors = [s for s in sectors if "error" not in s]

    avg_percent = (
        sum(m["percent"] for m in valid_markets) / len(valid_markets)
        if valid_markets else 0
    )
    strongest = max(valid_markets, key=lambda m: m["percent"]) if valid_markets else None
    weakest = min(valid_markets, key=lambda m: m["percent"]) if valid_markets else None
    strongest_sectors = sorted(valid_sectors, key=lambda s: s["percent"], reverse=True)[:3]
    weakest_sectors = sorted(valid_sectors, key=lambda s: s["percent"])[:3]

    if avg_percent > 0.25:
        tone = "positive"
        tone_sentence = "The broad market tone is positive so far."
    elif avg_percent < -0.25:
        tone = "cautious"
        tone_sentence = "The broad market tone is cautious so far."
    else:
        tone = "mixed"
        tone_sentence = "The broad market tone is mixed so far."

    def pct_line(item):
        sign = "+" if item["percent"] >= 0 else ""
        return f"{item['name']} is {sign}{item['percent']:.2f} percent"

    index_sentences = ". ".join(pct_line(m) for m in valid_markets)
    if index_sentences:
        index_sentences += "."

    leader_sentence = ""
    if strongest and weakest:
        leader_sentence = (
            f"The strongest of the three major indexes is {strongest['name']} at "
            f"{'+' if strongest['percent'] >= 0 else ''}{strongest['percent']:.2f} percent. "
            f"The weakest is {weakest['name']} at "
            f"{'+' if weakest['percent'] >= 0 else ''}{weakest['percent']:.2f} percent."
        )

    sector_leader_sentence = ""
    if strongest_sectors:
        sector_leader_sentence = (
            "Leading sectors include "
            + ", ".join(
                f"{s['name']} at {'+' if s['percent'] >= 0 else ''}{s['percent']:.2f} percent"
                for s in strongest_sectors
            )
            + "."
        )

    sector_laggard_sentence = ""
    if weakest_sectors:
        sector_laggard_sentence = (
            "The weakest sector groups include "
            + ", ".join(
                f"{s['name']} at {'+' if s['percent'] >= 0 else ''}{s['percent']:.2f} percent"
                for s in weakest_sectors
            )
            + "."
        )

    # Activity scoring
    index_move = max((abs(m["percent"]) for m in valid_markets), default=0)
    sector_move = max((abs(s["percent"]) for s in valid_sectors), default=0)
    mover_move = max([abs(m["percent"]) for m in (top_gainers + top_laggards)], default=0)

    activity_score = 0
    if index_move >= 1.0:
        activity_score += 2
    elif index_move >= 0.5:
        activity_score += 1
    if sector_move >= 1.5:
        activity_score += 2
    elif sector_move >= 0.75:
        activity_score += 1
    if mover_move >= 4.0:
        activity_score += 2
    elif mover_move >= 2.0:
        activity_score += 1
    if len(news_stories) >= 5:
        activity_score += 2
    elif len(news_stories) >= 3:
        activity_score += 1

    if activity_score >= 6:
        day_type = "high activity"
    elif activity_score >= 3:
        day_type = "active"
    else:
        day_type = "quiet"

    # Dynamic middle & close text
    if day_type == "high activity":
        dynamic_middle = (
            "Today qualifies as a high-activity session based on the size of the moves across indexes, sectors, "
            "large-cap stocks, and the amount of headline flow. "
            "On a day like this, the relationships between these pieces matter more than any single number. "
            "Strong index movement backed by broad sector participation can carry more weight than a move driven by only one group. "
            "If the largest stock movers line up with the strongest sectors, that can reinforce the idea that leadership is broadening. "
            "If they diverge, company-specific news or narrow positioning may be doing more of the work. "
            "This is also the kind of session where momentum can change quickly, so watch whether early leaders keep attracting buyers "
            "and whether weak groups continue to make new lows or begin to stabilize. "
            "Volume, breadth, and confirmation between the major indexes become especially important when the tape is moving fast."
        )
        dynamic_close = (
            "Because today's activity level is elevated, this is a session where it makes sense to stay alert for follow-through, "
            "reversals, and new headline catalysts. "
            "If the market keeps confirming the same message across indexes, sectors, and large-cap leaders, the trend is clearer. "
            "If those signals begin to split apart, the character of the session may be changing."
        )
    elif day_type == "active":
        dynamic_middle = (
            "Today looks like an active but not extreme session. "
            "There is enough movement to make leadership and rotation worth watching closely. "
            "The most useful question is whether the strongest areas can hold their advantage as the session develops. "
            "If sector leaders stay firm while the major indexes remain aligned, the market message is more consistent. "
            "If leadership rotates quickly from one group to another, the tape may be more tactical and less directional."
        )
        dynamic_close = (
            "With a moderate level of activity, the focus stays on confirmation. "
            "We want to see whether the current leaders remain in control or whether the market settles into a more mixed pattern."
        )
    else:
        dynamic_middle = (
            "Today is shaping up as a quieter session. "
            "That does not mean there is nothing to watch; it means the most useful information may come from smaller shifts in leadership "
            "rather than dramatic index moves. "
            "On quieter days, sector rotation and individual-stock strength can stand out more clearly because the major averages are not "
            "dominating the story."
        )
        dynamic_close = (
            "Because today's activity is relatively quiet, there is no reason to stretch the story beyond what the data supports. "
            "The main job is to keep an eye on whether new headlines or late-session movement change the character of the market."
        )

    if report_type.lower() == "close":
        session_context = (
            "Now that the regular session is wrapping up, the focus shifts from early direction to what actually held into the close. "
            "The closing tape can tell us whether buyers or sellers maintained control, whether sector leadership survived the full session, "
            "and whether late-day trading confirmed or challenged the story we saw earlier."
        )
        timing_context = (
            "For a closing report, the final hour matters because institutions rebalance positions, traders reduce risk, "
            "and late headlines can change the character of the day. "
            "The key question is whether the strongest indexes and sectors finished near their highs, faded into the bell, "
            "or reversed from earlier weakness."
        )
        wrap_context = (
            "Looking ahead to the next session, the main things to carry forward are today's strongest and weakest areas, "
            "whether leadership broadened or narrowed, and whether any late-day headlines could affect the next opening."
        )
    else:
        session_context = (
            "With the session getting underway, the focus is on whether the early direction can hold as volume builds "
            "and new information is priced into the market. "
            "The opening tape can change quickly, so we want to see whether index direction is confirmed by sector leadership "
            "and large-cap momentum."
        )
        timing_context = (
            "For an opening report, early moves can change quickly as more volume enters the market and new information is priced in. "
            "The key question is whether the strongest indexes and sectors keep their advantage or whether the tape rotates as the morning develops."
        )
        wrap_context = (
            "For the rest of the session, watch whether the major indexes confirm one another, whether sector leadership holds, "
            "and whether new headlines change the tone before the closing bell."
        )

    weather = get_nyc_weather()
    weather_condition = weather.get("condition", "unavailable")

    if weather_condition == "clear":
        weather_intro = "New York City is looking bright today, so let's start on an upbeat note."
    elif weather_condition == "rainy":
        weather_intro = "It's a rainy day in New York City, so we'll keep things calm and focused on the markets."
    elif weather_condition == "thunderstorms":
        weather_intro = "Stormy weather is moving through New York City, so we'll take a measured approach to today's market update."
    elif weather_condition == "snowy":
        weather_intro = "It's a snowy day in New York City. Let's settle in for today's market update."
    elif weather_condition == "foggy":
        weather_intro = "Foggy conditions in New York City give us a reminder to look carefully at the signals in today's markets."
    elif weather_condition == "cloudy":
        weather_intro = "It's cloudy in New York City, but we'll keep our focus clear on the latest market developments."
    else:
        weather_intro = "Let's take a look at today's market action and the latest developments."

    # ---------- Helper: create a polished scene ----------
    def polish_scene(base_image, scene_index, total_scenes):
        frame = Image.fromarray(base_image).convert("RGB")
        frame_draw = ImageDraw.Draw(frame)

        # Top accent rail
        frame_draw.rectangle((0, 0, width, 10), fill=(39, 104, 189))

        # Upper-right show label
        frame_draw.text(
            (735, 24),
            "MR. CHRISTIAN  •  DAILY MARKET UPDATE",
            fill=(170, 180, 197),
            font=load_font(20),
        )

        # Lower information rail
        frame_draw.rectangle((0, height - 46, width, height), fill=(7, 12, 22))
        frame_draw.text(
            (28, height - 35),
            f"{report_type.upper()}  •  {datetime.now().strftime('%b %d, %Y')}  •  PRIVATE PREVIEW",
            fill=(170, 180, 197),
            font=load_font(19),
        )
        frame_draw.text(
            (1110, height - 35),
            f"{scene_index:02d}/{total_scenes:02d}",
            fill=(170, 180, 197),
            font=load_font(19),
        )
        return np.asarray(frame)

    # ---------- Build list of (scene_image, narration_text) ----------
    scene_data = []  # list of (image, text)

    # 1. Title card
    image = Image.new("RGB", (width, height), (11, 18, 32))
    draw = ImageDraw.Draw(image)
    draw.text((70, 70), "Mr. Christian", fill=(245, 247, 250), font=load_font(72))
    draw.text((70, 175), "Daily Market Update", fill=(170, 180, 197), font=load_font(48))
    draw.rectangle((70, 245, 390, 253), fill=(39, 104, 189))
    draw.text((70, 285), f"Stock Market {report_type.title()}", fill=(245, 247, 250), font=load_font(54))
    draw.text((70, 365), datetime.now().strftime("%A, %B %d, %Y"), fill=(170, 180, 197), font=load_font(34))
    draw.text((70, 565), f"Session: {day_type.title()}", fill=(245, 247, 250), font=load_font(30))
    draw.text((70, 610), "Narrated private preview", fill=(170, 180, 197), font=load_font(24))

    title_text = (
        f"Welcome to the Mr. Christian Daily Market Update. {weather_intro} "
        f"{datetime.now().strftime('%A, %B %d, %Y')}. "
        f"This is the stock market {report_type.lower()} report. "
        f"Today's market is currently classified as a {day_type} session based on price movement, sector rotation, "
        f"large-cap movers, and headline flow."
    )
    scene_data.append((np.asarray(image), title_text))

    # 2. Major Index Board
    image = Image.new("RGB", (width, height), (11, 18, 32))
    draw = ImageDraw.Draw(image)
    draw.text((70, 55), "Major Index Board", fill=(245, 247, 250), font=load_font(58))
    draw.text((80, 155), "INDEX", fill=(170, 180, 197), font=load_font(28))
    draw.text((450, 155), "PRICE", fill=(170, 180, 197), font=load_font(28))
    draw.text((745, 155), "CHANGE", fill=(170, 180, 197), font=load_font(28))
    draw.text((985, 155), "PERCENT", fill=(170, 180, 197), font=load_font(28))

    y = 230
    for market in markets:
        if "error" in market:
            draw.text((80, y), f"{market['name']}: data unavailable", fill=(170, 180, 197), font=load_font(34))
        else:
            value_color = (55, 163, 27) if market["change"] >= 0 else (255, 51, 43)
            sign = "+" if market["change"] >= 0 else ""
            draw.text((80, y), market["name"], fill=(245, 247, 250), font=load_font(34))
            draw.text((450, y), f"{market['price']:,.2f}", fill=(245, 247, 250), font=load_font(34))
            draw.text((745, y), f"{sign}{market['change']:,.2f}", fill=value_color, font=load_font(34))
            draw.text((985, y), f"{sign}{market['percent']:.2f}%", fill=value_color, font=load_font(34))
        y += 100

    index_text = (
        f"First, the major United States stock indexes. {index_sentences} {tone_sentence} "
        f"That gives us the headline direction, but the index numbers are only the first layer of the story. "
        f"The next question is whether the move is broad, concentrated, or beginning to rotate."
    )
    scene_data.append((np.asarray(image), index_text))

    # 3. Index Leadership
    image = Image.new("RGB", (width, height), (11, 18, 32))
    draw = ImageDraw.Draw(image)
    draw.text((70, 55), "Index Leadership", fill=(245, 247, 250), font=load_font(58))
    draw.text((70, 150), f"Broad market tone: {tone}", fill=(170, 180, 197), font=load_font(34))
    if strongest:
        draw.text((80, 280), "Strongest index", fill=(170, 180, 197), font=load_font(30))
        draw.text((80, 340), f"{strongest['name']}  {'+' if strongest['percent'] >= 0 else ''}{strongest['percent']:.2f}%",
                  fill=(245, 247, 250), font=load_font(48))
    if weakest:
        draw.text((80, 470), "Weakest index", fill=(170, 180, 197), font=load_font(30))
        draw.text((80, 530), f"{weakest['name']}  {'+' if weakest['percent'] >= 0 else ''}{weakest['percent']:.2f}%",
                  fill=(245, 247, 250), font=load_font(48))

    scene_data.append((np.asarray(image), leader_sentence or "Here is the index leadership picture."))

    # 4. Sector Leaders
    image = Image.new("RGB", (width, height), (11, 18, 32))
    draw = ImageDraw.Draw(image)
    draw.text((70, 55), "Sector Leaders", fill=(245, 247, 250), font=load_font(58))
    y = 190
    for sector in strongest_sectors:
        sign = "+" if sector["percent"] >= 0 else ""
        draw.text((90, y), f"{sector['name']}: {sign}{sector['percent']:.2f}%",
                  fill=(55, 163, 27) if sector["percent"] >= 0 else (255, 51, 43), font=load_font(42))
        y += 120

    scene_data.append((np.asarray(image), sector_leader_sentence or "Here are the leading sectors."))

    # 5. Sector Laggards
    image = Image.new("RGB", (width, height), (11, 18, 32))
    draw = ImageDraw.Draw(image)
    draw.text((70, 55), "Sector Laggards", fill=(245, 247, 250), font=load_font(58))
    y = 190
    for sector in weakest_sectors:
        sign = "+" if sector["percent"] >= 0 else ""
        draw.text((90, y), f"{sector['name']}: {sign}{sector['percent']:.2f}%",
                  fill=(55, 163, 27) if sector["percent"] >= 0 else (255, 51, 43), font=load_font(42))
        y += 120

    scene_data.append((np.asarray(image), sector_laggard_sentence or "Here are the weakest sector groups."))

    # 6. News stories (can be multiple scenes)
    if news_stories:
        for page_index in range(0, len(news_stories), 3):
            page_stories = news_stories[page_index:page_index + 3]
            image = Image.new("RGB", (width, height), (11, 18, 32))
            draw = ImageDraw.Draw(image)
            draw.text((70, 55), "Top Market Stories", fill=(245, 247, 250), font=load_font(58))
            y = 150
            page_text_parts = []

            for story_index, story in enumerate(page_stories, start=page_index + 1):
                draw.text((80, y), f"{story_index}. {story['publisher']}", fill=(170, 180, 197), font=load_font(26))
                y += 45
                wrapped = textwrap.wrap(story["title"], width=54)[:3]
                for line in wrapped:
                    draw.text((100, y), line, fill=(245, 247, 250), font=load_font(30))
                    y += 42
                y += 42
                page_text_parts.append(f"Story {story_index}: {story['title']}. Source: {story['publisher']}.")

            draw.text((70, 655), "Headlines only • Verify full reporting before drawing conclusions",
                      fill=(170, 180, 197), font=load_font(21))

            news_text = " ".join(page_text_parts)
            if page_index == 0:
                news_text = "Now let's turn to the top market stories on the radar. " + news_text
            scene_data.append((np.asarray(image), news_text))
    else:
        image = Image.new("RGB", (width, height), (11, 18, 32))
        draw = ImageDraw.Draw(image)
        draw.text((70, 55), "Top Market Stories", fill=(245, 247, 250), font=load_font(58))
        draw.text((90, 260), "Headlines temporarily unavailable", fill=(245, 247, 250), font=load_font(40))
        draw.text((90, 330), "Continuing with verified market data", fill=(170, 180, 197), font=load_font(30))
        scene_data.append((np.asarray(image),
                           "Current market headlines are temporarily unavailable, so this report will stay focused on verified index, sector, and stock-price data."))

    # 7. Large-Cap Leaders
    image = Image.new("RGB", (width, height), (11, 18, 32))
    draw = ImageDraw.Draw(image)
    draw.text((70, 55), "Large-Cap Leaders", fill=(245, 247, 250), font=load_font(58))
    draw.text((70, 125), "Selected liquid watchlist", fill=(170, 180, 197), font=load_font(25))
    y = 205
    gainer_text_parts = []
    if top_gainers:
        for mover in top_gainers:
            sign = "+" if mover["percent"] >= 0 else ""
            draw.text((90, y), f"{mover['symbol']}  {mover['name']}", fill=(245, 247, 250), font=load_font(34))
            draw.text((885, y), f"{sign}{mover['percent']:.2f}%",
                      fill=(55, 163, 27) if mover["percent"] >= 0 else (255, 51, 43), font=load_font(38))
            y += 120
            gainer_text_parts.append(
                f"{mover['name']}, ticker {mover['symbol']}, at {sign}{mover['percent']:.2f} percent"
            )
    else:
        draw.text((90, 285), "Mover data temporarily unavailable", fill=(170, 180, 197), font=load_font(34))

    if gainer_text_parts:
        movers_text = (
            "Now for the large-cap mover check. Among our selected liquid watchlist, the strongest names include "
            + ", ".join(gainer_text_parts) + "."
        )
    else:
        movers_text = "Large-cap mover data is temporarily unavailable."
    scene_data.append((np.asarray(image), movers_text))

    # 8. Large-Cap Laggards
    image = Image.new("RGB", (width, height), (11, 18, 32))
    draw = ImageDraw.Draw(image)
    draw.text((70, 55), "Large-Cap Laggards", fill=(245, 247, 250), font=load_font(58))
    draw.text((70, 125), "Selected liquid watchlist", fill=(170, 180, 197), font=load_font(25))
    y = 205
    laggard_text_parts = []
    if top_laggards:
        for mover in top_laggards:
            sign = "+" if mover["percent"] >= 0 else ""
            draw.text((90, y), f"{mover['symbol']}  {mover['name']}", fill=(245, 247, 250), font=load_font(34))
            draw.text((885, y), f"{sign}{mover['percent']:.2f}%",
                      fill=(55, 163, 27) if mover["percent"] >= 0 else (255, 51, 43), font=load_font(38))
            y += 120
            laggard_text_parts.append(
                f"{mover['name']}, ticker {mover['symbol']}, at {sign}{mover['percent']:.2f} percent"
            )
    else:
        draw.text((90, 285), "Mover data temporarily unavailable", fill=(170, 180, 197), font=load_font(34))

    if laggard_text_parts:
        laggards_text = (
            "On the weaker side of the same watchlist, the laggards include "
            + ", ".join(laggard_text_parts) + ". "
            "These are selected large-cap names, not a ranking of every stock in the market."
        )
    else:
        laggards_text = "Laggard data is temporarily unavailable."
    scene_data.append((np.asarray(image), laggards_text))

    # 9. What To Watch
    image = Image.new("RGB", (width, height), (11, 18, 32))
    draw = ImageDraw.Draw(image)
    draw.text((70, 55), "What To Watch", fill=(245, 247, 250), font=load_font(58))
    items = [
        "• Does the opening direction hold?",
        "• Do leading sectors keep their strength?",
        "• Does market breadth improve or weaken?",
        "• Do new headlines change momentum?",
    ]
    y = 180
    for item in items:
        draw.text((90, y), item, fill=(245, 247, 250), font=load_font(34))
        y += 105

    scene_data.append((np.asarray(image), dynamic_middle))

    # 10. Session Checklist / Closing Takeaways
    image = Image.new("RGB", (width, height), (11, 18, 32))
    draw = ImageDraw.Draw(image)
    checklist_title = "Closing Takeaways" if report_type.lower() == "close" else "Session Checklist"
    draw.text((70, 55), checklist_title, fill=(245, 247, 250), font=load_font(58))
    draw.text((70, 120), f"Session type: {day_type.title()}", fill=(170, 180, 197), font=load_font(27))
    checklist_items = [
        "Major indexes confirming?",
        "Sector leadership holding?",
        "Market breadth improving?",
        "Large-cap momentum continuing?",
        "New headlines changing the tape?",
    ]
    y = 190
    for item in checklist_items:
        draw.text((95, y), f"-  {item}", fill=(245, 247, 250), font=load_font(34))
        y += 92

    scene_data.append((np.asarray(image), f"{session_context} {timing_context}"))

    # 11. Market Snapshot Recap
    image = Image.new("RGB", (width, height), (11, 18, 32))
    draw = ImageDraw.Draw(image)
    draw.text((70, 55), "Market Snapshot Recap", fill=(245, 247, 250), font=load_font(58))
    y = 175
    for market in valid_markets:
        sign = "+" if market["percent"] >= 0 else ""
        color = (55, 163, 27) if market["percent"] >= 0 else (255, 51, 43)
        draw.text((90, y), f"{market['name']}: {sign}{market['percent']:.2f}%", fill=color, font=load_font(40))
        y += 92
    if strongest_sectors:
        draw.text((90, 500), f"Top sector: {strongest_sectors[0]['name']}", fill=(245, 247, 250), font=load_font(34))
    draw.text((70, 645), "Informational purposes only • Not financial advice", fill=(170, 180, 197), font=load_font(24))

    scene_data.append((np.asarray(image), dynamic_close))

    # 12. Closing card
    image = Image.new("RGB", (width, height), (11, 18, 32))
    draw = ImageDraw.Draw(image)
    draw.text((70, 115), "Mr. Christian", fill=(245, 247, 250), font=load_font(72))
    draw.text((70, 225), "Daily Market Update", fill=(170, 180, 197), font=load_font(46))
    draw.rectangle((70, 300, 430, 308), fill=(39, 104, 189))
    draw.text((70, 360), "Direction |  Breadth |  Rotation |  Momentum", fill=(245, 247, 250), font=load_font(34))
    draw.text((70, 455), "Thanks for watching.", fill=(245, 247, 250), font=load_font(38))
    draw.text((70, 520), "Informational purposes only • Not financial advice", fill=(170, 180, 197), font=load_font(24))

    closing_text = (
        f"Before we wrap up, here is the key takeaway. {wrap_context} "
        f"Watch whether the major indexes confirm one another. "
        f"Watch whether the leading sectors maintain their strength. "
        f"Watch whether lagging sectors stabilize or weaken further. "
        f"Watch whether the strongest large-cap names continue to attract buyers. "
        f"And watch for new economic, earnings, policy, or company headlines that could change momentum. "
        f"This report is for informational purposes only and is not financial advice. "
        f"Always do your own research and make decisions based on your own objectives and risk tolerance. "
        f"This is Mr. Christian with your Daily Market Update."
    )
    scene_data.append((np.asarray(image), closing_text))

    # ---------- Polish all scenes ----------
    total_scenes = len(scene_data)
    polished = []
    for idx, (img, text) in enumerate(scene_data, start=1):
        polished.append((polish_scene(img, idx, total_scenes), text))

    # ---------- Generate per-scene audio + write synchronized video ----------
    temp_dir = Path(tempfile.gettempdir())
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    silent_path = temp_dir / f"market-{report_type.lower()}-{timestamp}-silent.mp4"
    final_audio_path = temp_dir / f"market-{report_type.lower()}-{timestamp}-full.mp3"
    narrated_path = temp_dir / f"market-{report_type.lower()}-{timestamp}-narrated.mp4"

    voice = os.environ.get("TTS_VOICE", "en-US-GuyNeural")
    audio_clips = []

    writer = imageio.get_writer(
        silent_path,
        fps=fps,
        codec="libx264",
        quality=6,
        macro_block_size=None,
    )

    try:
        for i, (scene_img, text) in enumerate(polished):
            # Generate audio for this scene
            clip_path = temp_dir / f"scene-{i:02d}-{timestamp}.mp3"
            edge_tts.Communicate(text, voice=voice, rate="-4%").save_sync(str(clip_path))
            audio_clips.append(clip_path)

            # Measure duration
            result = subprocess.run(
                [imageio_ffmpeg.get_ffmpeg_exe(), "-i", str(clip_path)],
                capture_output=True, text=True
            )
            duration = 3.0  # fallback
            for line in result.stderr.splitlines():
                if "Duration" in line:
                    time_str = line.split("Duration:")[1].split(",")[0].strip()
                    h, m, s = time_str.split(":")
                    duration = int(h) * 3600 + int(m) * 60 + float(s)
                    break

            frames_needed = max(1, int(duration * fps))
            for _ in range(frames_needed):
                writer.append_data(scene_img)

            print(f"Scene {i+1}/{total_scenes}: {duration:.1f}s → {frames_needed} frames", flush=True)

    finally:
        writer.close()

    # Concatenate all audio clips
    concat_list = temp_dir / f"concat-{timestamp}.txt"
    with open(concat_list, "w") as f:
        for clip in audio_clips:
            f.write(f"file '{clip}'\n")

    subprocess.run(
        [
            imageio_ffmpeg.get_ffmpeg_exe(), "-y",
            "-f", "concat", "-safe", "0",
            "-i", str(concat_list),
            "-c", "copy",
            str(final_audio_path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    # Mux video + full audio
    try:
        subprocess.run(
            [
                imageio_ffmpeg.get_ffmpeg_exe(), "-y",
                "-i", str(silent_path),
                "-i", str(final_audio_path),
                "-c:v", "copy",
                "-c:a", "aac",
                "-b:a", "192k",
                "-shortest",
                str(narrated_path),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return narrated_path
    except Exception as exc:
        print(f"Narration mux failed; returning silent video: {exc}")
        return silent_path


def upload_video(video_path, report_type, markets):
    youtube = youtube_service()
    date_text = datetime.now().strftime("%B %d, %Y")
    lines = []
    for market in markets:
        if "error" in market:
            lines.append(f"{market['name']}: data unavailable")
        else:
            sign = "+" if market["change"] >= 0 else ""
            lines.append(f"{market['name']}: {market['price']:,.2f} ({sign}{market['percent']:.2f}%)")
    body = {"snippet": {"title": f"Stock Market {report_type.title()} - {date_text}",
                        "description": f"Daily stock market {report_type.lower()} update.\n\n" + "\n".join(lines) + "\n\nFor informational purposes only. Not financial advice.",
                        "categoryId": "25"},
            "status": {"privacyStatus": "private", "selfDeclaredMadeForKids": False}}
    media = MediaFileUpload(str(video_path), mimetype="video/mp4", resumable=True)
    upload = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    while response is None:
        _, response = upload.next_chunk()
    return response


HOME_TEMPLATE = '''<!doctype html>
<html><head><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Stock Market YouTube Bot</title><style>
body{background:#0b1220;color:white;font-family:Arial,sans-serif;margin:0;padding:24px}.dashboard{max-width:900px;margin:auto;background:#111827;padding:24px;border-radius:16px}h1{margin-top:0}p{color:#aab4c5}table{width:100%;border-collapse:collapse;margin-top:20px;background:#182235}th,td{padding:14px;text-align:left;border-bottom:1px solid #334155}th{background:#1f2937}tr:last-child td{border-bottom:none}.buttons{display:flex;flex-wrap:wrap;gap:12px;margin-top:22px}a.button{display:inline-block;padding:12px 16px;border-radius:10px;background:#2563eb;color:white;text-decoration:none;font-weight:bold}a.secondary{background:#374151}.notice{margin-top:20px;padding:14px;border:1px solid #334155;border-radius:10px;color:#d1d5db}
</style></head><body><div class="dashboard"><h1>Stock Market YouTube Bot</h1><p>Latest available market data</p>
<table><tr><th>Index</th><th>Price</th><th>Change</th><th>Percent</th></tr>
{% for market in markets %}{% if market.error %}<tr><td>{{ market.name }}</td><td colspan="3">{{ market.error }}</td></tr>{% else %}<tr><td>{{ market.name }}</td><td>{{ "{:,.2f}".format(market.price) }}</td><td style="color:{{ market.color }}">{{ "{:+,.2f}".format(market.change) }}</td><td style="color:{{ market.color }}">{{ "{:+.2f}%".format(market.percent) }}</td></tr>{% endif %}{% endfor %}
</table><div class="buttons"><a class="button" href="/authorize">Connect YouTube</a><a class="button secondary" href="/youtube/status">Check YouTube</a><a class="button secondary" href="/run/open">Upload Private Open Video</a><a class="button secondary" href="/run/close">Upload Private Close Video</a><a class="button secondary" href="/job/status">Video Job Status</a></div><div class="notice">Videos are uploaded as <strong>Private</strong>. Open and close videos now run as background jobs, so you can leave the page while Railway renders and uploads them.</div></div></body></html>'''


@app.route("/")
def home():
    return render_template_string(HOME_TEMPLATE, markets=get_market_data())


@app.route("/authorize")
def authorize():
    flow = Flow.from_client_config(client_config(), scopes=YOUTUBE_SCOPE, redirect_uri=REDIRECT_URI)
    authorization_url, state = flow.authorization_url(access_type="offline", include_granted_scopes="true", prompt="consent")
    flow.redirect_uri = REDIRECT_URI    
    session["oauth_state"] = state
    session["code_verifier"] = flow.code_verifier
    return redirect(authorization_url)

@app.route("/oauth2callback")
def oauth2callback():
    state = session.get("oauth_state")
    if not state:
        return "OAuth state is missing. Return home and tap Connect YouTube again.", 400
    flow = Flow.from_client_config(
    client_config(), scopes=YOUTUBE_SCOPE, state=state, redirect_uri=REDIRECT_URI
    )
    flow.redirect_uri = REDIRECT_URI
    flow.code_verifier = session.get("code_verifier")
    flow.fetch_token(
    authorization_response=request.url
    )
    token = flow.credentials.refresh_token
    if not token:
        return "<h2>No refresh token was returned. Return home and reconnect.</h2>", 400
    return f'''<html><head><meta name="viewport" content="width=device-width, initial-scale=1"><style>body{{font-family:Arial;padding:24px;background:#0b1220;color:white}}code{{display:block;overflow-wrap:anywhere;padding:16px;background:#111827;border-radius:10px}}</style></head><body><h2>YouTube authorization succeeded</h2><p>Copy the token below. In Railway, add a variable named <strong>YOUTUBE_REFRESH_TOKEN</strong>, paste this value, and deploy.</p><code>{token}</code><p>Keep this token private. Do not post a screenshot of it.</p></body></html>'''


@app.route("/youtube/status")
def youtube_status():
    try:
        youtube = youtube_service()
        items = youtube.channels().list(part="snippet", mine=True).execute().get("items", [])
        if not items:
            return "<h2>Connected, but no YouTube channel was found.</h2>", 404
        return f"<h2>YouTube connected successfully</h2><p>Channel: {items[0]['snippet']['title']}</p><p><a href='/'>Return to dashboard</a></p>"
    except Exception as exc:
        print(f"YouTube status error: {type(exc).__name__}: {exc}", flush=True)
        return f"<h2>YouTube connection problem</h2><pre>{exc}</pre>", 500


def is_nyse_trading_day():
    today = datetime.now().date()
    nyse = mcal.get_calendar("NYSE")
    schedule = nyse.schedule(start_date=today.isoformat(), end_date=today.isoformat())
    return not schedule.empty


def run_scheduled_upload(report_type):
    if not is_nyse_trading_day():
        print(f"NYSE is closed today. Skipping scheduled {report_type.lower()} video.", flush=True)
        return

    print(f"Starting scheduled private {report_type.lower()} video.", flush=True)
    background_private_upload(report_type)

def background_private_upload(report_type):
    video_path = None
    try:
        with JOB_LOCK:
            JOB_STATUS["running"] = True
            JOB_STATUS["report_type"] = report_type
            JOB_STATUS["message"] = f"Generating private {report_type.lower()} video..."
            JOB_STATUS["video_id"] = None

        print(f"Background {report_type} video job started.", flush=True)

        markets = get_market_data()

        with JOB_LOCK:
            JOB_STATUS["message"] = f"Rendering private {report_type.lower()} video..."

        video_path = make_market_video(report_type, markets)

        with JOB_LOCK:
            JOB_STATUS["message"] = f"Uploading private {report_type.lower()} video to YouTube..."

        response = upload_video(video_path, report_type, markets)
        video_id = response.get("id")

        with JOB_LOCK:
            JOB_STATUS["running"] = False
            JOB_STATUS["message"] = f"Private {report_type.lower()} video uploaded successfully."
            JOB_STATUS["video_id"] = video_id

        print(f"Background {report_type} video uploaded: {video_id}", flush=True)

    except Exception as exc:
        print(f"Background {report_type} upload failed: {type(exc).__name__}: {exc}", flush=True)
        with JOB_LOCK:
            JOB_STATUS["running"] = False
            JOB_STATUS["message"] = f"{report_type} upload failed: {type(exc).__name__}: {exc}"
            JOB_STATUS["video_id"] = None

    finally:
        if video_path and video_path.exists():
            video_path.unlink(missing_ok=True)


def start_private_upload(report_type):
    cron_secret = os.environ.get("CRON_SECRET")
    if cron_secret and request.args.get("key") != cron_secret:
        return "Unauthorized", 401

    with JOB_LOCK:
        if JOB_STATUS["running"]:
            current = JOB_STATUS["report_type"] or "market"
            return (
                f"<h2>A video job is already running</h2>"
                f"<p>The private {current.lower()} video is still being generated/uploaded.</p>"
                f"<p><a href='/job/status'>Check job status</a></p>"
                f"<p><a href='/'>Return to dashboard</a></p>",
                409,
            )

        JOB_STATUS["running"] = True
        JOB_STATUS["report_type"] = report_type
        JOB_STATUS["message"] = f"Starting private {report_type.lower()} video..."
        JOB_STATUS["video_id"] = None

    worker = threading.Thread(
        target=background_private_upload,
        args=(report_type,),
        daemon=True,
        name=f"{report_type.lower()}-video-job",
    )
    worker.start()

    return (
        f"<html><head><meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<style>body{{font-family:Arial;padding:24px;background:#0b1220;color:white}}"
        f"a{{color:#60a5fa}}</style></head><body>"
        f"<h2>Private {report_type} video started</h2>"
        f"<p>You can leave this page. Railway will keep generating and uploading the video in the background.</p>"
        f"<p><a href='/job/status'>Check job status</a></p>"
        f"<p><a href='/'>Return to dashboard</a></p>"
        f"</body></html>"
    )


@app.route("/job/status")
def job_status():
    with JOB_LOCK:
        running = JOB_STATUS["running"]
        report_type = JOB_STATUS["report_type"]
        message = JOB_STATUS["message"]
        video_id = JOB_STATUS["video_id"]

    status_text = "Running" if running else "Idle"
    video_line = f"<p>YouTube video ID: {video_id}</p>" if video_id else ""

    return (
        "<html><head><meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<meta http-equiv='refresh' content='10'>"
        "<style>body{font-family:Arial;padding:24px;background:#0b1220;color:white}"
        "a{color:#60a5fa}.card{background:#111827;padding:20px;border-radius:14px;max-width:700px}</style>"
        "</head><body><div class='card'>"
        f"<h2>Video Job Status: {status_text}</h2>"
        f"<p>{message}</p>"
        f"<p>Report type: {report_type or 'None'}</p>"
        f"{video_line}"
        "<p>This page refreshes every 10 seconds.</p>"
        "<p><a href='/'>Return to dashboard</a></p>"
        "</div></body></html>"
    )


@app.route("/run/open")
def run_open():
    return start_private_upload("Open")


@app.route("/run/close")
def run_close():
    return start_private_upload("Close")


# ================= SCIENCE VIDEO JOB =================
def render_science_video(scene_data):
    fps = 6
    tempdir = Path(tempfile.gettempdir())
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    silent_path = tempdir / f"science-{timestamp}-silent.mp4"
    final_audio_path = tempdir / f"science-{timestamp}-full.mp3"
    narrated_path = tempdir / f"science-{timestamp}-narrated.mp4"
    voice = os.environ.get("TTS_VOICE", "en-US-GuyNeural")
    audio_clips = []
    writer = imageio.get_writer(str(silent_path), fps=fps, codec="libx264", quality=6, macro_block_size=None)
    try:
        for i, (scene_img, text) in enumerate(scene_data):
            clip_path = tempdir / f"science-scene-{i:02d}-{timestamp}.mp3"
            edge_tts.Communicate(text, voice, rate="-4%").save_sync(str(clip_path))
            audio_clips.append(clip_path)
            result = subprocess.run(
                [imageio_ffmpeg.get_ffmpeg_exe(), "-i", str(clip_path)],
                capture_output=True, text=True,
            )
            duration = 3.0
            for line in result.stderr.splitlines():
                if "Duration" in line:
                    time_str = line.split("Duration:")[1].split(",")[0].strip()
                    h, m, s = time_str.split(":")
                    duration = int(h) * 3600 + int(m) * 60 + float(s)
                    break
            for _ in range(max(1, int(duration * fps))):
                writer.append_data(scene_img)
    finally:
        writer.close()

    concat_list = tempdir / f"science-concat-{timestamp}.txt"
    with open(concat_list, "w") as f:
        for clip in audio_clips:
            f.write(f"file '{clip}'\n")
    subprocess.run(
        [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-f", "concat", "-safe", "0",
         "-i", str(concat_list), "-c", "copy", str(final_audio_path)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        subprocess.run(
            [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-i", str(silent_path),
             "-i", str(final_audio_path), "-c:v", "copy", "-c:a", "aac",
             "-b:a", "192k", "-shortest", str(narrated_path)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return narrated_path
    except Exception as exc:
        print(f"Science narration mux failed, returning silent video: {exc}", flush=True)
        return silent_path


def upload_science_video(video_path, title, description):
    youtube = youtube_service()
    body = {
        "snippet": {"title": title[:100], "description": description, "categoryId": "27"},
        "status": {"privacyStatus": "private", "selfDeclaredMadeForKids": False},
    }
    media = MediaFileUpload(str(video_path), mimetype="video/mp4", resumable=True)
    insert_request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    while response is None:
        _, response = insert_request.next_chunk()
    return response


def background_science_upload():
    import science
    video_path = None
    try:
        with JOB_LOCK:
            JOB_STATUS["running"] = True
            JOB_STATUS["report_type"] = "Science"
            JOB_STATUS["message"] = "Researching and writing science episode..."
            JOB_STATUS["video_id"] = None
        episode = science.build_episode()
        with JOB_LOCK:
            JOB_STATUS["message"] = "Rendering science video..."
        video_path = render_science_video(science.make_science_scenes(episode))
        with JOB_LOCK:
            JOB_STATUS["message"] = "Uploading private science video..."
        response = upload_science_video(video_path, episode["title"], episode["description"])
        science.record_history(episode)
        with JOB_LOCK:
            JOB_STATUS["running"] = False
            JOB_STATUS["message"] = "Science video uploaded as private."
            JOB_STATUS["video_id"] = response.get("id")
        print(f"Science video uploaded: {response.get('id')}", flush=True)
    except Exception as exc:
        print(f"Science job failed: {type(exc).__name__}: {exc}", flush=True)
        with JOB_LOCK:
            JOB_STATUS["running"] = False
            JOB_STATUS["message"] = f"Science job failed: {type(exc).__name__}: {exc}"
            JOB_STATUS["video_id"] = None
    finally:
        if video_path and Path(video_path).exists():
            Path(video_path).unlink(missing_ok=True)


@app.route("/run/science")
def run_science():
    cron_secret = os.environ.get("CRON_SECRET")
    if cron_secret and request.args.get("key") != cron_secret:
        return "Unauthorized", 401
    with JOB_LOCK:
        if JOB_STATUS["running"]:
            return '<h2>A video job is already running</h2><p><a href="/job/status">Check job status</a></p>', 409
        JOB_STATUS["running"] = True
        JOB_STATUS["report_type"] = "Science"
        JOB_STATUS["message"] = "Starting science video..."
        JOB_STATUS["video_id"] = None
    threading.Thread(target=background_science_upload, daemon=True, name="science-video-job").start()
    return '<h2>Science video started</h2><p><a href="/job/status">Check job status</a></p>'


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "cron-science":
        background_science_upload()
    elif len(sys.argv) > 1 and sys.argv[1] in ("cron-open", "cron-close"):
        run_scheduled_upload("Open" if sys.argv[1] == "cron-open" else "Close")
    else:
        app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))

