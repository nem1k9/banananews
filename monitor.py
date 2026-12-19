#!/usr/bin/env python3
"""Мониторинг источников без хранения состояния: смотрит, что появилось с прошлого запуска по расписанию.

  python3 monitor.py              # JSON с новым или строка NOTHING_NEW
  python3 monitor.py --hours 6    # окно вручную (например, для первого/пробного запуска)

Расписание (Киев, минута :23) задано в SLOTS; окно = от прошлого слота до сейчас.
Разделы ответа:
  news      — свежие (≤6 ч) материалы о CS2 в окне; одна тема из разных источников склеена (поле also),
              темы, похожие на последние посты канала, выброшены
  finished  — матчи S/A-тира, закончившиеся в окне (пост с результатом)
  upcoming  — матчи S/A-тира, до начала которых ~1.5–2.5 часа (опрос «кто победит?»)
Повторы дополнительно отсекаются по ленте канала: `python3 tg.py seen <key>`.
"""
import datetime as dt, email.utils, html, json, os, re, subprocess, sys, xml.etree.ElementTree as ET
import requests
import bo3, tg

UA = bo3.UA
MSK = bo3.MSK
NOW = dt.datetime.now(dt.timezone.utc)
SLOT_MINUTE = 23
SLOT_HOURS = [0, 1, 2] + list(range(9, 24))  # должно совпадать с расписанием задачи
POLL_LEAD = dt.timedelta(minutes=90)          # опрос минимум за 1.5 часа до матча
POLL_MAX_LEAD = dt.timedelta(hours=8)
MAX_NEWS_AGE = dt.timedelta(hours=6)          # старше — не новость, даже если окно больше

CSKW = re.compile(r"CS2|CS:GO|Counter-Strike|HLTV|Major|BLAST Rivals|BLAST Bounty|BLAST Premier|PGL|IEM|ESL Pro|Vitality|NAVI|Spirit|FaZe|MOUZ|Falcons|FURIA|G2|Astralis|MongolZ|donk|ZywOo|s1mple|m0NESY|NiKo", re.I)
GNEWS = "https://news.google.com/rss/search?hl=en-US&gl=US&ceid=US:en&q="
FEEDS = [
    # Escorenews обычно первым публикует цитаты и инсайды на русском (раньше cybersport.ru на часы)
    ("Escorenews", "https://news.google.com/rss/search?q=site:escorenews.com/ru/csgo/news+when:1d&hl=ru&gl=RU&ceid=RU:ru",
     lambda it: not re.search(r"прогноз|кэф|трансляц|стрим", it["title"], re.I)),
    ("cybersport.ru", "https://www.cybersport.ru/rss/materials", lambda it: "/tags/cs2/" in it["link"]),
    ("dust2.us", "https://www.dust2.us/rss", None),
    # HLTV напрямую через браузер (hltv.py), не через Google News: см. hltv_direct()
    # расширенные источники (через Google News RSS: прямые ленты закрыты Cloudflare)
    ("CS2 hubs", GNEWS + "(site:hltv.org+OR+site:esports.gg+OR+site:dexerto.com+OR+site:dotesports.com+OR+site:hawk.live+OR+site:egamersworld.com)+counter-strike+when:1d",
     lambda it: CSKW.search(it["title"]) and not re.search(r"Dota|LoL|Valorant|GTA|Fortnite|Overwatch|Rainbow|Betting Tips|Qualifier|home of competitive|livescore|Matches &|vs\. .* at ", it["title"], re.I)),
    ("Reddit r/GO", GNEWS + "site:reddit.com/r/GlobalOffensive+when:1d", lambda it: CSKW.search(it["title"]) and not re.search(r"megathread|help|bug|fix|elo|FPS|Thoughts|prediction", it["title"], re.I)),
    ("CS2 общий", GNEWS + "CS2+counter-strike+when:1d", lambda it: CSKW.search(it["title"])),
    # русскоязычные сайты и интервью/цитаты
    ("RU сайты", "https://news.google.com/rss/search?q=(site:esports.ru+OR+site:cyber.sports.ru+OR+site:championat.com/cybersport+OR+site:bo3.gg+OR+site:vpesports.com+OR+site:kanobu.ru+OR+site:sportarena.com)+CS2+when:1d&hl=ru&gl=RU&ceid=RU:ru",
     lambda it: CSKW.search(it["title"]) and not re.search(r"прогноз|кэф|ставк|трансляц|стрим|Live|против", it["title"], re.I)),
    ("Интервью/цитаты", GNEWS + "(CS2+OR+HLTV)+(interview+OR+said+OR+says+OR+reveals+OR+CEO)+when:1d",
     lambda it: CSKW.search(it["title"]) and not re.search(r"Betting|Prediction|Tip", it["title"], re.I)),
    ("Steam (Valve)","https://store.steampowered.com/feeds/news/app/730/?l=russian", None),
    # GosuGamers и RU.CSGO: прямых RSS нет, берём через Google News
    ("GosuGamers / RU.CSGO", GNEWS + "(site:gosugamers.net+OR+site:csgo.com)+CS2+when:1d",
     lambda it: CSKW.search(it["title"]) and not re.search(r"Betting|Prediction|Tip|прогноз|ставк", it["title"], re.I)),
]


def slots_around(now):
    """Времена запусков (UTC) за ±2 суток."""
    out = []
    base = now.astimezone(MSK).replace(minute=SLOT_MINUTE, second=0, microsecond=0)
    for day in range(-2, 3):
        for h in SLOT_HOURS:
            out.append((base + dt.timedelta(days=day)).replace(hour=h).astimezone(dt.timezone.utc))
    return sorted(out)


def window(hours=None):
    if hours:
        return NOW - dt.timedelta(hours=hours), NOW + dt.timedelta(hours=1)
    s = slots_around(NOW)
    cur = max(t for t in s if t <= NOW + dt.timedelta(minutes=10))  # текущий запуск (с запасом на задержку)
    prev = max(t for t in s if t < cur)
    nxt = min(t for t in s if t > cur)
    return prev, nxt


def parse_date(s):
    try:
        d = email.utils.parsedate_to_datetime(s)
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except Exception:
        return None


def iso(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def _fetch(url):
    """Google News режет частые запросы: ответы кэшируются на 12 минут, при блокировке берётся последний кэш."""
    import hashlib, time
    p = "/tmp/monitor_cache_" + hashlib.md5(url.encode()).hexdigest()
    if "news.google.com" in url and os.path.exists(p) and time.time() - os.path.getmtime(p) < 720:
        return open(p, "rb").read()
    try:
        c = requests.get(url, headers=UA, timeout=15).content
        ET.fromstring(c)
        if "news.google.com" in url:
            open(p, "wb").write(c)
        return c
    except Exception:
        if os.path.exists(p):
            return open(p, "rb").read()
        raise


def rss(source, url, keep, start, max_age=MAX_NEWS_AGE):
    out = []
    try:
        root = ET.fromstring(_fetch(url))
    except Exception as e:
        print(f"warn: {source}: {e}", file=sys.stderr)
        return out
    for it in root.findall(".//item"):
        d = parse_date(it.findtext("pubDate") or "")
        if not d or d <= max(start, NOW - max_age) or d > NOW + dt.timedelta(minutes=5):
            continue
        enc = it.find("enclosure")
        item = {"source": source, "title": re.sub(r"\s+-\s+[\w.]+\.(org|com|us|gg|ru)$", "", html.unescape(it.findtext("title") or "").strip()),
                "link": it.findtext("link") or "", "date_kyiv": d.astimezone(MSK).strftime("%H:%M"),
                "image": enc.attrib.get("url") if enc is not None else None,
                "summary": re.sub(r"<[^>]+>", "", html.unescape(it.findtext("description") or ""))[:300]}
        if keep and not keep(item):
            continue
        out.append(item)
    return out


def hltv_direct(start, max_age):
    """Новости HLTV напрямую: время публикации и текст статьи (а не только заголовок)."""
    try:
        r = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "hltv.py"), "8"],
                           capture_output=True, text=True, timeout=240)
        items = json.loads(r.stdout)
    except Exception as e:
        print(f"warn: HLTV: {e}", file=sys.stderr)
        return []
    out = []
    for it in items:
        if not it.get("unix"):
            continue
        d = dt.datetime.fromtimestamp(it["unix"], dt.timezone.utc)
        if d <= max(start, NOW - max_age) or d > NOW + dt.timedelta(minutes=5):
            continue
        if re.search(r"Short news|Player Profile|Prediction|Ranking", it["title"]):
            continue
        out.append({"source": "HLTV", "title": it["title"], "link": it["link"], "date_kyiv": d.astimezone(MSK).strftime("%H:%M"),
                    "image": it.get("image"), "summary": re.sub(r"\n{2,}", "\n", it.get("text", ""))[:1500]})
    return out


STOP = {"the", "and", "for", "with", "after", "over", "from", "into", "says", "cs2", "counter", "strike", "hltv", "org",
        "team", "esports", "gaming", "news", "update", "major", "blast", "pgl", "iem", "esl", "fall", "spring", "season",
        "2026", "2027", "dust2", "us", "singapore", "stage", "round", "premier", "vac", "valve", "nuke", "mirage", "inferno", "ancient", "anubis", "overpass", "train", "vertigo"}


def entities(text):
    """Опорные слова: латинские имена (команды, игроки, турниры), числа и счёт. Одинаковы в RU и EN заголовках."""
    t = text.lower().replace("ё", "е")
    words = set(re.findall(r"[a-z][a-z0-9'._-]{1,}", t)) | set(re.findall(r"\b\d+[:\-]\d+\b", t))
    ru = set(w for w in re.findall(r"[а-я]{5,}", t))
    words = {w.strip("._-'") for w in words}
    return {w for w in words if w and w not in STOP}, {w[:6] for w in ru}


def similar(a, b):
    (la, ra), (lb, rb) = a, b
    common = la & lb
    score = any(re.fullmatch(r'\d+[:\-]\d+', w) for w in common)  # тот же счёт = тот же матч
    if len(common) >= 3 or (len(common) >= 2 and score):
        return True
    rc = ra & rb  # русские основы слов: одна пара команд в другом матче/сюжете не считается повтором
    return len(common) >= 2 and len(rc) >= 7


def channel_posts():
    h = tg.channel_html()
    return [html.unescape(re.sub(r"<[^>]+>", " ", x)) for x in re.findall(r'js-message_text[^>]*>(.*?)</div>', h, re.S)]


def dedupe(news):
    """Склеивает одну тему из разных источников и выкидывает то, что уже было в канале."""
    posted = [entities(p) for p in channel_posts()[-30:]]
    clusters = []
    for n in sorted(news, key=lambda n: n["source"] != "cybersport.ru"):  # русский источник — основной
        e = entities(n["title"] + " " + n["summary"][:120])
        if any(similar(e, p) for p in posted):
            continue
        for c in clusters:
            if similar(e, c["_e"]):
                c["also"].append(f'{n["source"]}: {n["title"]}')
                break
        else:
            clusters.append({**n, "also": [], "_e": e})
    for c in clusters:
        c.pop("_e")
    return clusters


def main():
    hours = None
    if "--hours" in sys.argv:
        hours = float(sys.argv[sys.argv.index("--hours") + 1])
    start, nxt = window(hours)

    news = []
    for src, url, keep in FEEDS:
        news += rss(src, url, keep, start, dt.timedelta(hours=hours) if hours else MAX_NEWS_AGE)
    news += hltv_direct(start, dt.timedelta(hours=hours) if hours else MAX_NEWS_AGE)
    news = dedupe(news)

    finished, upcoming = [], []
    today = NOW.astimezone(MSK).date()
    for d in (today - dt.timedelta(days=1), today):
        try:
            for m in bo3.day_list("finished", str(d), False):
                end = iso(m.get("end_utc"))
                if end and start < end <= NOW:
                    finished.append(m)
        except Exception as e:
            print(f"warn: bo3 finished: {e}", file=sys.stderr)
    # опрос делает тот запуск, после которого до матча останется меньше POLL_LEAD
    lo, hi = (NOW, NOW + dt.timedelta(hours=3)) if hours else (NOW + POLL_LEAD, nxt + POLL_LEAD)
    for d in (today, today + dt.timedelta(days=1)):
        try:
            for m in bo3.day_list("upcoming", str(d), False):
                st = iso(m["start_utc"])
                if st and lo < st <= hi and st - NOW <= POLL_MAX_LEAD:
                    m["starts_kyiv"] = st.astimezone(MSK).strftime("%d.%m %H:%M")
                    m["starts_in_min"] = int((st - NOW).total_seconds() // 60)
                    upcoming.append(m)
        except Exception as e:
            print(f"warn: bo3 upcoming: {e}", file=sys.stderr)

    if not (news or finished or upcoming):
        print(f"NOTHING_NEW (окно с {start.astimezone(MSK):%H:%M} по Киеву)")
        return
    print(json.dumps({"now_kyiv": NOW.astimezone(MSK).strftime("%Y-%m-%d %H:%M"),
                      "window_from_kyiv": start.astimezone(MSK).strftime("%Y-%m-%d %H:%M"),
                      "news": news, "finished": finished, "upcoming": upcoming}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
