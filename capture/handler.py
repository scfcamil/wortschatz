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


def german_lemma(text):
    words = clean(text).split()
    if words and words[0].casefold() in ("der", "die", "das"):
        words = words[1:]
    return words[0] if len(words) == 1 else clean(text)


def german_wiktionary_info(text):
    """Fetch lightweight German gender/POS metadata from Wiktionary."""
    lemma = german_lemma(text)
    if not lemma:
        return "", set()
    url = "https://de.wiktionary.org/w/api.php?" + urllib.parse.urlencode({
        "action": "parse", "page": lemma, "prop": "wikitext", "format": "json", "formatversion": "2",
    })
    article = ""
    poses = set()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Wortschatz-App/1.0"})
        with urllib.request.urlopen(req, timeout=4) as r:
            wikitext = json.load(r).get("parse", {}).get("wikitext", "")

        match = re.search(r"(?:Geschlecht|Genus)\s*=\s*([^|}\n]+)", wikitext, re.I)
        if match:
            gender = match.group(1).strip().casefold()
            gender_aliases = {
                "m": "masculinum", "männlich": "masculinum", "maskulin": "masculinum", "maskulinum": "masculinum",
                "f": "femininum", "weiblich": "femininum", "feminin": "femininum", "femininum": "femininum",
                "n": "neutrum", "sächlich": "neutrum", "neutrum": "neutrum",
            }
            article = ARTICLES.get(gender_aliases.get(gender, gender), article)
            if article:
                poses.add("noun")
        match = re.search(r"{{[^}]*?(Maskulinum|Femininum|Neutrum)[^}]*}}", wikitext, re.I)
        if match:
            article = ARTICLES.get(match.group(1).casefold(), article)
            if article:
                poses.add("noun")

        low = wikitext.casefold()
        if re.search(r"wortart[^}\n]*subst|substantiv", low):
            poses.add("noun")
        if re.search(r"wortart[^}\n]*(adjektiv|partizip)|adjective", low):
            poses.add("adjective")
        if re.search(r"wortart[^}\n]*adverb", low):
            poses.add("adverb")
        if re.search(r"{{wortart\|verb\|de}}", low):
            poses.add("verb")
        if re.search(r"{{wortart\|subst(?:antiv)?\|de}}", low):
            poses.add("noun")
    except Exception:
        pass

    if article:
        poses.add("noun")
    return article, poses


def german_article(text):
    article, _ = german_wiktionary_info(text)
    return article


def strip_guessed_article(text):
    cleaned = clean(text)
    words = cleaned.split()
    if words and words[0].casefold() in ("der", "die", "das"):
        return " ".join(words[1:])
    return cleaned


def format_german_side(text, pos):
    cleaned = strip_guessed_article(text) if pos in ("adjective", "adverb") else clean(text)
    if pos == "noun":
        words = cleaned.split()
        if words and words[0].casefold() in ("der", "die", "das"):
            return cleaned
        article, _ = german_wiktionary_info(cleaned)
        return f"{article} {cleaned}" if article else cleaned
    if pos == "adjective":
        return f"{cleaned} (adj)" if cleaned else clean(text)
    if pos == "adverb":
        return f"{cleaned} (adv)" if cleaned else clean(text)
    return cleaned


def add_german_article(text):
    cleaned = clean(text)
    if not cleaned:
        return cleaned
    words = cleaned.split()
    if words and words[0].casefold() in ("der", "die", "das"):
        return cleaned
    article = german_article(cleaned)
    return f"{article} {cleaned}" if article else cleaned


def short_meaning(text):
    text = clean(text).strip("()[]{}")
    text = re.sub(r"^(?:a|an|the)\b\s*", "", text, flags=re.I)
    words = re.findall(r"[\w'-]+", text)
    return " ".join(words[:2]).lower() if words else ""


def concise_meaning(text):
    """Accept only a usable 1-2 word synonym/equivalent, not a grammar fragment."""
    candidate = short_meaning(text)
    if not candidate:
        return ""
    words = candidate.split()
    if len(words) > 2:
        return ""
    if words[0] in {"a", "an", "the", "act", "of", "to", "for", "with", "by", "from", "in", "on", "at", "one", "some", "something"}:
        return ""
    if words[-1] in {"a", "an", "the", "of", "to", "for", "with", "by", "from", "in", "on", "at", "and"}:
        return ""
    if candidate in {"act", "state", "process", "instance", "quality", "condition", "method"}:
        return ""
    return candidate


def dictionary_senses(query):
    """Return English POS senses and short synonyms/meanings without extra dependencies."""
    query = short_meaning(query).split()[0] if query else ""
    if not query:
        return {}, {}
    url = "https://api.dictionaryapi.dev/api/v2/entries/en/" + urllib.parse.quote(query)
    senses = {}
    synonyms = {}
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Wortschatz-App/1.0"})
        with urllib.request.urlopen(req, timeout=4) as r:
            entries = json.load(r)
        if not isinstance(entries, list):
            return senses, synonyms
        for entry in entries:
            for meaning in entry.get("meanings", []):
                raw_pos = str(meaning.get("partOfSpeech", "")).casefold()
                pos = {"noun": "noun", "verb": "verb", "adjective": "adjective", "adverb": "adverb"}.get(raw_pos)
                if not pos:
                    continue

                candidates = []
                for synonym in meaning.get("synonyms", [])[:3]:
                    candidate = concise_meaning(synonym)
                    if candidate:
                        candidates.append(candidate)
                for definition in meaning.get("definitions", [])[:2]:
                    for synonym in definition.get("synonyms", [])[:3]:
                        candidate = concise_meaning(synonym)
                        if candidate:
                            candidates.append(candidate)

                unique = []
                for candidate in candidates:
                    if candidate not in unique:
                        unique.append(candidate)
                if unique:
                    senses.setdefault(pos, []).extend(unique[:2])

                for synonym in meaning.get("synonyms", []) + [
                    synonym
                    for definition in meaning.get("definitions", [])
                    for synonym in definition.get("synonyms", [])
                ]:
                    candidate = short_meaning(synonym)
                    if candidate:
                        synonyms.setdefault(pos, [])
                        if candidate not in synonyms[pos]:
                            synonyms[pos].append(candidate)
    except Exception:
        pass
    return senses, synonyms


def english_meanings(german_word, fallback, pos=None):
    """Return the primary English translation plus at most one short second meaning."""
    fallback = clean(fallback)
    query_words = re.findall(r"[A-Za-z]+(?:-[A-Za-z]+)*", fallback)
    query = ""
    if query_words:
        query = query_words[0].casefold()
        if query in ("a", "an", "the") and len(query_words) > 1:
            query = query_words[1].casefold()
    if not query:
        query = german_lemma(german_word).casefold()

    senses, _ = dictionary_senses(query)
    candidates = []
    if fallback:
        candidates.append(short_meaning(fallback) or fallback)

    pos_senses = senses.get(pos, []) if pos else []
    if not pos_senses:
        pos_senses = []
    for sense in pos_senses:
        if sense and sense.casefold() not in {candidate.casefold() for candidate in candidates}:
            candidates.append(sense)
        if len(candidates) == 2:
            break

    return "; ".join(candidates[:2]) if candidates else fallback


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
    if src not in LANGS or tgt not in LANGS or src == tgt:
        return respond(400, {"error": "from and to must be distinct languages: de, it, or en"})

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

    if not is_word:
        return respond(200, {
            "translation": translation,
            "de": "",
            "other": "",
            "display": translation,
            "saved": False,
            "duplicate": False,
            "cards": [],
        })

    if src == "de":
        de_raw = text
        en_primary = translation if tgt == "en" else translate(german_lemma(text), "de", "en")
    elif src == "en":
        en_primary = text
        de_raw = translation if tgt == "de" else translate(text, "en", "de")
    else:  # src == "it"
        de_raw = translation if tgt == "de" else translate(text, "it", "de")
        en_primary = translate(german_lemma(de_raw), "de", "en")

    de_raw = clean(de_raw)
    en_primary = clean(en_primary)
    is_word = is_word and word_count(de_raw) <= MAX_WORDS + 1

    card_payloads = []
    if is_word:
        _, wiki_poses = german_wiktionary_info(de_raw)
        english_senses, _ = dictionary_senses(en_primary)
        poses = wiki_poses | set(english_senses)

        if "noun" in poses and "verb" in poses:
            ordered_poses = ["noun", "verb"]
        else:
            priority = ("noun", "verb", "adjective", "adverb")
            ordered_poses = [next((pos for pos in priority if pos in poses), "")]

        for pos in ordered_poses:
            card_text = german_pos_translation(en_primary, pos) if pos == "verb" else de_raw
            de = format_german_side(card_text, pos)
            other = english_meanings(de, en_primary, pos or None)
            lemma = german_lemma(card_text)
            key = f"{lemma.casefold()}#{pos}" if pos else lemma.casefold()
            card_payloads.append({"word": key, "de": de, "other": other,
                                  "lang": "en", "pos": pos})

    saved = duplicate = False
    card_results = []
    for payload in card_payloads:
        try:
            item = dict(payload)
            item.update({"status": "pending", "created_at": int(time.time())})
            table().put_item(
                Item=item,
                ConditionExpression="attribute_not_exists(word)",
            )
            saved = True
            card_results.append({"de": payload["de"], "other": payload["other"],
                                 "status": "✓", "saved": True, "duplicate": False})
        except ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            duplicate = True
            card_results.append({"de": payload["de"], "other": payload["other"],
                                 "status": "↺", "saved": False, "duplicate": True})

    display = " — ".join(
        f'{card["de"]} – {card["other"]} {card["status"]}'
        for card in card_results
    ) if card_results else translation

    return respond(200, {
        "translation": translation,
        "de": card_payloads[0]["de"] if card_payloads else clean(de_raw),
        "other": card_payloads[0]["other"] if card_payloads else en_primary,
        "display": display,
        "saved": saved,
        "duplicate": duplicate,
        "cards": card_results,
    })


def german_pos_translation(text, pos):
    """Translate an English word for the requested POS when the pair is ambiguous."""
    if pos != "verb":
        return clean(text)
    lemma = german_lemma(text)
    verb_input = lemma if lemma.casefold().startswith(("to ", "er ")) else f"to {lemma}"
    try:
        translated = translate(verb_input, "en", "de")
        return strip_guessed_article(clean(translated))
    except Exception:
        return clean(text)
