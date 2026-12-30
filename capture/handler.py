"""Capture Lambda: called by the Apple Watch shortcut.

POST {"text": "cane", "from": "it", "to": "de"}   header: x-api-key: <secret>
 -> translates with DeepL API Free and answers immediately
 -> if it's a single word (or word + article) stores it in DynamoDB as "pending" for the push Lambda
"""
import base64
import hmac
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import boto3
from botocore.exceptions import ClientError

DEEPL_URL = os.environ.get("DEEPL_URL", "https://api-free.deepl.com/v2/translate")
MAX_WORDS = int(os.environ.get("MAX_WORDS", "2"))
# language code -> (DeepL source code, DeepL target code)
LANGS = {"de": ("DE", "DE"), "it": ("IT", "IT"), "en": ("EN", os.environ.get("EN_VARIANT", "EN-GB"))}

_params = {}
_table = None


def param(name):
    if name not in _params:
        ssm = boto3.client("ssm")
        _params[name] = ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]
    return _params[name]


def table():
    global _table
    if _table is None:
        _table = boto3.resource("dynamodb").Table(os.environ["TABLE"])
    return _table


def clean(text):
    text = re.sub(r"\s+", " ", text or "").strip()
    return text.strip(" .,;:!?¡¿\"'«»“”")


def word_count(text):
    return len(re.findall(r"[\w'-]+", text))


def lower_first(text):
    return text[:1].lower() + text[1:] if text else text


ARTICLES = {"masculinum": "der", "femininum": "die", "neutrum": "das"}
FALLBACK_ARTICLES = {
    "haus": "das", "schmetterling": "der", "hund": "der", "katze": "die",
    "frau": "die", "mann": "der", "kind": "das", "tisch": "der",
    "stuhl": "der", "apfel": "der", "buch": "das", "auto": "das",
}


def german_lemma(text):
    words = clean(text).split()
    if words and words[0].casefold() in ("der", "die", "das"):
        words = words[1:]
    return words[0] if len(words) == 1 else clean(text)


def german_article(text):
    """Get a noun's grammatical gender from German Wiktionary, when available."""
    lemma = german_lemma(text)
    if not lemma:
        return ""
    url = "https://de.wiktionary.org/w/api.php?" + urllib.parse.urlencode({
        "action": "parse", "page": lemma, "prop": "wikitext", "format": "json", "formatversion": "2",
    })
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Wortschatz-App/1.0"})
        with urllib.request.urlopen(req, timeout=4) as r:
            wikitext = json.load(r).get("parse", {}).get("wikitext", "")
        match = re.search(r"(?:Geschlecht|Genus)\s*=\s*([^|}\n]+)", wikitext, re.I)
        if match:
            gender = match.group(1).strip().casefold()
            if gender in ARTICLES:
                return ARTICLES[gender]
        match = re.search(r"{{[^}]*?(Maskulinum|Femininum|Neutrum)[^}]*}}", wikitext, re.I)
        if match:
            return ARTICLES.get(match.group(1).casefold(), "")
    except Exception:
        pass
    return FALLBACK_ARTICLES.get(lemma.casefold(), "")


def add_german_article(text):
    words = clean(text).split()
    if not words:
        return text
    if words[0].casefold() in ("der", "die", "das"):
        return clean(text)
    article = german_article(text)
    return f"{article} {text}" if article else text


def english_meanings(german_word, fallback):
    """Return up to two English meanings, preferring the free dictionary API."""
    lemma = german_lemma(german_word)
    english = clean(fallback)

    query_words = re.findall(r"[A-Za-z]+(?:-[A-Za-z]+)*", english)
    if query_words:
        query = query_words[0].casefold()
        if query in ("a", "an", "the") and len(query_words) > 1:
            query = query_words[1].casefold()
    else:
        query = lemma.casefold() if lemma else ""

    candidates = []
    if query:
        url = "https://api.dictionaryapi.dev/api/v2/entries/en/" + urllib.parse.quote(query)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Wortschatz-App/1.0"})
            with urllib.request.urlopen(req, timeout=4) as r:
                entries = json.load(r)
            if isinstance(entries, list):
                for entry in entries:
                    for meaning in entry.get("meanings", []):
                        for definition in meaning.get("definitions", []):
                            text = clean(definition.get("definition", ""))
                            if text and text.casefold() not in {x.casefold() for x in candidates}:
                                candidates.append(text)
                            if len(candidates) == 2:
                                break
                        if len(candidates) == 2:
                            break
                    if len(candidates) == 2:
                        break
        except Exception:
            pass

    return "; ".join(candidates[:2]) if candidates else english


def translate(text, src, tgt):
    body = json.dumps({
        "text": [text],
        "source_lang": LANGS[src][0],
        "target_lang": LANGS[tgt][1],
    }).encode()
    req = urllib.request.Request(DEEPL_URL, body, {
        "Authorization": f"DeepL-Auth-Key {param(os.environ['DEEPL_KEY_PARAM'])}",
        "Content-Type": "application/json",
    })
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.load(r)["translations"][0]["text"]


def respond(status, payload):
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json; charset=utf-8"},
        "body": json.dumps(payload, ensure_ascii=False),
    }


def handler(event, context):
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    if not hmac.compare_digest(headers.get("x-api-key", ""), param(os.environ["API_SECRET_PARAM"])):
        return respond(401, {"error": "unauthorized"})

    raw = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return respond(400, {"error": "body must be JSON"})

    text = clean(data.get("text", ""))
    src, tgt = str(data.get("from", "")).lower(), str(data.get("to", "")).lower()
    if not text or len(text) > 500:
        return respond(400, {"error": "text missing or too long"})
    if src not in LANGS or tgt not in LANGS or src == tgt or "de" not in (src, tgt):
        return respond(400, {"error": "from/to must be de<->it or de<->en"})

    is_word = word_count(text) <= MAX_WORDS
    if is_word and src != "de":
        text = lower_first(text)  # dictation capitalises: "Cane" -> "cane" (else DeepL may treat it as a name)

    try:
        translation = translate(text, src, tgt)
    except urllib.error.HTTPError as e:
        if e.code == 456:
            return respond(503, {"error": "DeepL monthly quota reached", "display": "DeepL quota reached"})
        return respond(502, {"error": f"DeepL error {e.code}", "display": "Translation failed"})
    except (urllib.error.URLError, TimeoutError):
        return respond(504, {"error": "DeepL unreachable", "display": "Translation failed"})

    if is_word:
        translation = clean(translation)

    if src == "de":
        de = add_german_article(text)
        if tgt == "en":
            english_fallback = translation
        else:
            try:
                english_fallback = translate(german_lemma(de), "de", "en")
            except Exception:
                english_fallback = translation
        other = english_meanings(de, english_fallback)
        lang = "en"
    else:
        de = add_german_article(translation)
        try:
            english_fallback = text if src == "en" else translate(german_lemma(de), "de", "en")
        except Exception:
            english_fallback = text
        other = english_meanings(de, english_fallback)
        lang = "en"

    is_word = is_word and word_count(de) <= MAX_WORDS + 1

    saved = duplicate = False
    if is_word:
        try:
            table().put_item(
                Item={
                    "word": de.casefold(),
                    "de": de,
                    "other": other,
                    "lang": lang,
                    "status": "pending",
                    "created_at": int(time.time()),
                },
                ConditionExpression="attribute_not_exists(word)",
            )
            saved = True
        except ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            duplicate = True

    return respond(200, {
        "translation": translation,
        "de": de,
        "other": other,
        "display": (f"{de} – {other}" + (" ✓" if saved else " ↺" if duplicate else "")) if is_word else translation,
        "saved": saved,
        "duplicate": duplicate,
    })
