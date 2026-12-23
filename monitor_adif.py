#!/usr/bin/env python3
"""Monitor de convocatorias ADIF. Python 3.12; solo biblioteca estándar."""
from __future__ import annotations

import argparse
import copy
import hashlib
import http.client
import html
import json
import logging
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path

LOG = logging.getLogger("avisos-adif")
DEFAULT_URL = "https://www.adif.es/w/pni26-01-personal-operativo"
DEFAULT_TITLE = "ADIF · PNI26/01 Personal Operativo"
UA = "Avisos-ADIF/2.0 (monitor de convocatorias publicas)"
SCHEMA = 2
UUID = re.compile(r"/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/?$", re.I)
VOID = set("area base br col embed hr img input link meta param source track wbr".split())
SKIP = {"script", "style", "noscript", "template", "nav", "footer"}
PRIORITY = r"^\(\d{2}\.\d{2}\.\d{4}\)|bases|resoluci[oó]n|instrucciones|preguntas m[aá]s frecuentes"


class MonitorError(Exception):
    pass


def env_int(name, default, low, high):
    raw = os.getenv(name) or str(default)
    try:
        val = int(raw)
    except ValueError:
        raise MonitorError(f"{name} debe ser un número entero") from None
    if not low <= val <= high:
        raise MonitorError(f"{name} debe estar entre {low} y {high}")
    return val


def env_bool(name, default):
    raw = (os.getenv(name) or str(int(default))).strip().lower()
    if raw not in {"0", "1", "true", "false"}:
        raise MonitorError(f"{name} debe ser 0 o 1")
    return raw in {"1", "true"}


def utcnow():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def allowed_url(url, hosts):
    try:
        parts = urllib.parse.urlsplit(url)
        return (parts.scheme == "https" and parts.hostname in hosts and
                parts.username is None and parts.password is None and parts.port in (None, 443))
    except ValueError:
        return False


@dataclass(frozen=True)
class Config:
    page_url: str = DEFAULT_URL
    title: str = DEFAULT_TITLE
    state_file: Path = Path("state.json")
    hosts: tuple[str, ...] = ("www.adif.es", "adif.es")
    scope: str = ".rs-content-template"
    expected_text: str = "PNI26/01"
    doc_prefix: str = "/documents/"
    check_text: bool = True
    max_fails: int = 6
    confirmations: int = 2
    min_docs: int = 1
    max_drop_percent: int = 50
    attempts: int = 3
    timeout: int = 25
    verify_mode: str = "off"
    verify_pattern: str = PRIORITY
    verify_limit: int = 3
    verify_interval: int = 3600
    max_pdf_bytes: int = 5 * 1024 * 1024
    token: str = ""
    chat_id: str = ""
    thread_id: str = ""
    require_telegram: bool = False

    @classmethod
    def from_env(cls):
        url = os.getenv("PAGE_URL") or DEFAULT_URL
        allowed = os.getenv("ALLOWED_HOSTS") or "www.adif.es,adif.es"
        hosts = tuple(x.strip().lower() for x in allowed.split(",") if x.strip())
        obj = cls(
            page_url=url, title=os.getenv("MONITOR_TITLE") or DEFAULT_TITLE,
            state_file=Path(os.getenv("STATE_FILE") or "state.json"), hosts=hosts,
            scope=os.getenv("CONTENT_SCOPE") or ".rs-content-template",
            expected_text=os.getenv("EXPECTED_TEXT") if os.getenv("EXPECTED_TEXT") is not None else "PNI26/01",
            doc_prefix=os.getenv("DOCUMENT_PATH_PREFIX") or "/documents/",
            check_text=env_bool("CHECK_TEXT", True), max_fails=env_int("MAX_FAILS", 6, 1, 100),
            confirmations=env_int("CONFIRMATIONS", 2, 2, 10), min_docs=env_int("MIN_DOCS", 1, 0, 1000),
            max_drop_percent=env_int("MAX_DROP_PERCENT", 50, 1, 100),
            attempts=env_int("FETCH_ATTEMPTS", 3, 1, 5), timeout=env_int("FETCH_TIMEOUT", 25, 5, 60),
            verify_mode=(os.getenv("VERIFY_MODE") or "off").strip().lower(),
            verify_pattern=os.getenv("VERIFY_PATTERN") or PRIORITY,
            verify_limit=env_int("VERIFY_LIMIT", 3, 1, 10),
            verify_interval=env_int("VERIFY_INTERVAL", 3600, 900, 604800),
            max_pdf_bytes=env_int("MAX_PDF_BYTES", 5*1024*1024, 1024, 20*1024*1024),
            token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(), chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
            thread_id=os.getenv("TELEGRAM_THREAD_ID", "").strip(), require_telegram=env_bool("REQUIRE_TELEGRAM", False),
        )
        if not allowed_url(obj.page_url, obj.hosts):
            raise MonitorError("PAGE_URL debe ser HTTPS y pertenecer a ALLOWED_HOSTS")
        if not re.fullmatch(r"(?:#[\w-]+|\.[\w-]+|[a-zA-Z][\w-]*)", obj.scope):
            raise MonitorError("CONTENT_SCOPE admite un ID (#id), clase (.clase) o etiqueta (main)")
        if not obj.doc_prefix.startswith("/") or not obj.doc_prefix.endswith("/"):
            raise MonitorError("DOCUMENT_PATH_PREFIX debe empezar y terminar por /")
        if obj.verify_mode not in {"off", "metadata", "hash"}:
            raise MonitorError("VERIFY_MODE debe ser off, metadata o hash")
        try:
            re.compile(obj.verify_pattern, re.I)
        except re.error:
            raise MonitorError("VERIFY_PATTERN no es una expresión regular válida") from None
        if len(obj.title) > 160:
            raise MonitorError("MONITOR_TITLE debe tener como máximo 160 caracteres")
        return obj


class ScopedParser(HTMLParser):
    """Extrae únicamente el bloque de convocatoria; conserva enlaces de acordeones cerrados."""
    def __init__(self, scope):
        super().__init__(convert_charrefs=True)
        self.scope = scope
        self.stack = []
        self.matched = 0
        self.text = []
        self.links = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        parent_active, parent_skip = (self.stack[-1][1:3] if self.stack else (False, False))
        match = (attrs.get("id") == self.scope[1:] if self.scope.startswith("#") else
                 self.scope[1:] in (attrs.get("class") or "").split() if self.scope.startswith(".") else
                 tag == self.scope.lower())
        if match and not parent_active:
            self.matched += 1
        active = parent_active or match
        skip = parent_skip or tag in SKIP
        if active and not skip and tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])
        if tag not in VOID:
            self.stack.append((tag, active, skip))
        elif active and not skip and tag == "br":
            self.text.append(" ")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack)-1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        if self.stack and self.stack[-1][1] and not self.stack[-1][2]:
            self.text.append(data)


def document_from_url(url, config):
    if not allowed_url(url, config.hosts):
        return None
    parts = urllib.parse.urlsplit(url)
    path = urllib.parse.unquote(parts.path)
    if not path.startswith(config.doc_prefix):
        return None
    match = UUID.search(path)
    key = UUID.sub("", path)
    # Conserva la clave de la V1: ruta con nombre, sin UUID ni query string.
    label = key.rsplit("/", 1)[-1].replace("+", " ")
    label = re.sub(r"\.pdf$", "", label, flags=re.I)
    if not label or any(ord(c) < 32 for c in key):
        return None
    t = urllib.parse.parse_qs(parts.query).get("t", [""])[0]
    clean_url = urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))
    return key, {"label": label, "t": t, "uuid": match.group(1).lower() if match else "", "href": clean_url}


def analyse(raw, config, base_url=None):
    parser = ScopedParser(config.scope)
    parser.feed(raw)
    parser.close()
    if parser.matched != 1:
        raise MonitorError(f"Se esperaba un bloque {config.scope}; encontrados {parser.matched}")
    body = " ".join(" ".join(parser.text).split())
    if not body or (config.expected_text and config.expected_text.casefold() not in body.casefold()):
        raise MonitorError("Contenido esperado no encontrado; no se modifica la referencia")
    docs = {}
    for link in parser.links:
        found = document_from_url(urllib.parse.urljoin(base_url or config.page_url, link), config)
        if found is None:
            continue
        key, doc = found
        if key in docs and (docs[key]["uuid"], docs[key]["t"]) != (doc["uuid"], doc["t"]):
            raise MonitorError("Dos versiones distintas comparten la misma ruta; revisión ambigua")
        docs[key] = doc
    if len(docs) < config.min_docs:
        raise MonitorError(f"Solo {len(docs)} documentos detectados (mínimo {config.min_docs})")
    return docs, hashlib.sha256(body.encode("utf-8")).hexdigest()


class AllowRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, hosts):
        self.hosts = hosts
        super().__init__()

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not allowed_url(newurl, self.hosts):
            raise MonitorError("Redirección a un dominio o protocolo no permitido")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_url(url, hosts, timeout, method="GET", data=None):
    if not allowed_url(url, hosts):
        raise MonitorError("Destino de red no permitido")
    req = urllib.request.Request(url, data=data, method=method, headers={
        "User-Agent": UA, "Accept-Language": "es-ES,es;q=0.9", "Accept-Encoding": "identity"})
    opener = urllib.request.build_opener(AllowRedirect(hosts))
    return opener.open(req, timeout=timeout)


def safe_error(exc):
    # No muestra URL, tokens, cabeceras ni cuerpos de respuesta.
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, MonitorError):
        return str(exc)
    return type(exc).__name__


def retry_after(value, fallback):
    if value is None:
        return fallback
    try:
        return max(0, int(value))
    except (ValueError, TypeError):
        try:
            return max(0, int((parsedate_to_datetime(value)-datetime.now(timezone.utc)).total_seconds()))
        except (ValueError, TypeError, OverflowError):
            return fallback


def retryable_http(code):
    return code in (408, 429) or 500 <= code < 600


def fetch_page(config, sleep=time.sleep):
    last = "desconocido"
    for i in range(config.attempts):
        wait = 5 * (i+1)
        try:
            with open_url(config.page_url, config.hosts, config.timeout) as response:
                if response.headers.get_content_type() not in ("text/html", "application/xhtml+xml"):
                    raise MonitorError("Respuesta no HTML")
                raw = response.read(8*1024*1024+1)
                if len(raw) > 8*1024*1024:
                    raise MonitorError("HTML excede el límite de 8 MiB")
                charset = response.headers.get_content_charset() or "utf-8"
                try:
                    decoded = raw.decode(charset)
                except (UnicodeError, LookupError):
                    raise MonitorError("Codificación HTML no válida") from None
                return analyse(decoded, config, response.geturl())
        except (OSError, ValueError, http.client.HTTPException, MonitorError) as exc:
            last = safe_error(exc)
            if isinstance(exc, urllib.error.HTTPError):
                if not retryable_http(exc.code):
                    break
                wait = retry_after(exc.headers.get("Retry-After"), wait)
            LOG.warning("Lectura ADIF %d/%d fallida: %s", i+1, config.attempts, last)
            if i+1 < config.attempts:
                if wait > 60:
                    break  # Respeta Retry-After; se retoma en la siguiente ejecución.
                sleep(wait)
    raise MonitorError(f"No se pudo validar la página: {last}")


def empty_state(config):
    return {"schema_version": SCHEMA, "page_url": config.page_url, "initialized": False,
            "docs": {}, "text_hash": None, "pending_hash": None, "pending_text_count": 0,
            "fail_count": 0, "outage_notified": False, "pending_removals": {}, "outbox": [],
            "metadata_checked": {}, "last_success_day": None}


def legacy_uuid(doc):
    try:
        match = UUID.search(urllib.parse.unquote(urllib.parse.urlsplit(doc["href"]).path))
        return match.group(1).lower() if match else ""
    except (ValueError, KeyError, TypeError):
        return ""


def load_state(config):
    if not config.state_file.exists():
        return empty_state(config)
    try:
        with config.state_file.open(encoding="utf-8") as source:
            old = json.load(source)
        if not isinstance(old, dict) or not isinstance(old.get("docs"), dict):
            raise ValueError
        if old.get("schema_version", 1) not in (1, SCHEMA):
            raise ValueError
        for key, doc in old["docs"].items():
            if not isinstance(key, str) or not isinstance(doc, dict) or not all(isinstance(doc.get(k), str) for k in ("label", "href", "t")):
                raise ValueError
        if old.get("schema_version", 1) == 1:
            state = empty_state(config)
            state.update(docs=old["docs"], initialized=True, fail_count=old.get("fail_count", 0))
            for doc in state["docs"].values():
                doc["uuid"] = legacy_uuid(doc)
            # El hash previo correspondía a toda la página; la primera lectura válida establece el nuevo.
            LOG.info("Migración V1: documentos conservados; se recalibrará el hash de texto")
        else:
            state = empty_state(config)
            state.update(old)
            if state["page_url"] != config.page_url:
                raise MonitorError("STATE_FILE pertenece a otra PAGE_URL; utilice un estado independiente")
        if (type(state["fail_count"]) is not int or state["fail_count"] < 0 or
            type(state["initialized"]) is not bool or type(state["outage_notified"]) is not bool or
            type(state["pending_text_count"]) is not int or state["pending_text_count"] < 0 or
            not isinstance(state["pending_removals"], dict) or not isinstance(state["metadata_checked"], dict) or
            not isinstance(state["outbox"], list) or
            any(not isinstance(m, str) for m in state["outbox"]) or
            any(type(n) is not int or n < 0 for n in state["pending_removals"].values()) or
            any(not isinstance(n, (int,float)) for n in state["metadata_checked"].values()) or
            any(state[x] is not None and not isinstance(state[x], str) for x in ("text_hash", "pending_hash"))):
            raise ValueError
        return state
    except (OSError, ValueError, TypeError, KeyError):
        raise MonitorError("state.json ilegible o incompatible; se conserva sin sobrescribir") from None


def save_state(config, state):
    path = config.state_file
    payload = (json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    if path.exists() and path.read_bytes() == payload:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False) as f:
            tmp = Path(f.name)
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp is not None and tmp.exists():
            tmp.unlink()


def same_version(old, new):
    return old.get("t", "") == new.get("t", "") and old.get("uuid", legacy_uuid(old)) == new.get("uuid", "")


def bounded_pdf_metadata(doc, config):
    """Verifica cabeceras/huella solo en documentos prioritarios. No guarda PDF ni contenido."""
    url = doc["href"]
    with open_url(url, config.hosts, min(config.timeout, 8), method="HEAD") as r:
        info = {key: r.headers.get(header) for key, header in (("etag", "ETag"), ("modified", "Last-Modified"), ("size", "Content-Length")) if r.headers.get(header)}
    if config.verify_mode == "hash":
        try:
            size = int(info.get("size", "-1"))
        except ValueError:
            size = -1
        if 0 < size <= config.max_pdf_bytes:
            with open_url(url, config.hosts, min(config.timeout, 8)) as r:
                data = r.read(config.max_pdf_bytes+1)
                if len(data) <= config.max_pdf_bytes and data.startswith(b"%PDF-"):
                    info["sha256"] = hashlib.sha256(data).hexdigest()
    return info


def verify_priority(docs, state, config, now=None):
    if config.verify_mode == "off":
        return set()
    now = time.time() if now is None else now
    checked = state["metadata_checked"]
    candidates = [k for k, d in docs.items() if re.search(config.verify_pattern, d["label"], re.I)
                  and now - checked.get(k, 0) >= config.verify_interval]
    changed = set()
    for key in sorted(candidates, key=lambda k: (checked.get(k, 0), k))[:config.verify_limit]:
        old = state["docs"].get(key, {})
        doc = docs[key]
        previous = old.get("meta", {}) if same_version(old, doc) else {}
        try:
            info = bounded_pdf_metadata(doc, config)
            # Si ambas huellas están disponibles son la referencia principal; si no, compara cabeceras comunes.
            if "sha256" in info and "sha256" in previous:
                different = info["sha256"] != previous["sha256"]
            else:
                different = any(info[k] != previous[k] for k in ("etag", "modified", "size") if k in info and k in previous)
            if different:
                changed.add(key)
            # No retener una huella antigua si las cabeceras revelan un cambio y no se obtuvo la nueva huella.
            doc["meta"] = {**({} if different else previous), **info}
        except (OSError, ValueError, http.client.HTTPException, MonitorError) as exc:
            LOG.warning("Verificación opcional de documento fallida: %s", safe_error(exc))
        checked[key] = now
    return changed


def escape(text):
    return html.escape(str(text), quote=True)


def link(doc, config):
    href = doc["href"]
    label = escape(doc["label"][:400])
    if not allowed_url(href, config.hosts) or len(escape(href)) > 1200:
        return f"• {label} (véase la página oficial)"
    return f'• <a href="{escape(href)}">{label}</a>'


def telegram_units(s):
    # Mide conservadoramente incluso el marcado HTML y caracteres astrales.
    return len(s.encode("utf-16-le")) // 2


def build_messages(config, sections, marker="🚨"):
    header = f"{marker} <b>{escape(config.title)}</b>"
    footer = f'\n\n🔗 <a href="{escape(config.page_url)}">Página oficial</a>'
    if telegram_units(footer) > 700:
        footer = ""
    limit = 3800
    out = []
    current = header
    for title, lines in sections:
        lines = lines or [""]
        prefix = f"\n\n{title}"
        for idx, line in enumerate(lines):
            block = (prefix if idx == 0 else "") + ("\n" + line if line else "")
            if telegram_units(current + block + footer) > limit:
                if current != header:
                    out.append(current + footer)
                current = header
                block = prefix + ("\n" + line if line else "")
            if telegram_units(current + block + footer) > limit:
                # Nunca corta una etiqueta HTML ni una entidad a medias.
                block = prefix + "\n• Documento con nombre/enlace demasiado largo; consulte la página oficial."
            current += block
    if current != header:
        out.append(current + footer)
    return out


def record_failure(state, config, reason):
    state["fail_count"] += 1
    state["pending_removals"] = {}
    state["pending_hash"] = None
    state["pending_text_count"] = 0
    LOG.warning("Comprobación inválida (%d/%d): %s", state["fail_count"], config.max_fails, reason)
    if state["fail_count"] >= config.max_fails and not state["outage_notified"]:
        state["outbox"].extend(build_messages(config, [("⚠️ <b>Monitor temporalmente sin acceso</b>",
            [f"{state['fail_count']} comprobaciones consecutivas fallidas. El último estado válido se conserva."])], marker="⚠️"))
        state["outage_notified"] = True
    return state["fail_count"] >= config.max_fails


def apply_snapshot(state, docs, text_hash, config, verify=True):
    """Compara y encola cambios. No toca disco ni Telegram."""
    old = state["docs"]
    if not docs and old:
        raise MonitorError("Inventario vacío inesperado; no se retiran todos los documentos")
    if old and 100 * len(set(old) - set(docs)) > config.max_drop_percent * len(old):
        raise MonitorError("Desaparición masiva de documentos; se conserva el último estado válido")
    for key, doc in docs.items():
        if key in old and same_version(old[key], doc) and isinstance(old[key].get("meta"), dict):
            doc["meta"] = copy.deepcopy(old[key]["meta"])
        elif key in old and not same_version(old[key], doc):
            state["metadata_checked"].pop(key, None)
    updated_extra = verify_priority(docs, state, config) if verify else set()
    sections = []
    if state["outage_notified"]:
        sections.append(("✅ <b>Monitor recuperado</b>", ["La página vuelve a responder correctamente."]))
    state["fail_count"] = 0
    state["outage_notified"] = False
    state["last_success_day"] = datetime.now(timezone.utc).date().isoformat()
    if not state["initialized"]:
        state["initialized"] = True
        state["docs"] = docs
        state["text_hash"] = text_hash
        sections.append(("✅ <b>Vigilancia activada</b>", [f"Documentos de referencia: {len(docs)}. Se avisará de los próximos cambios."]))
    else:
        new_keys = sorted(set(docs)-set(old))
        upd_keys = sorted(k for k in set(docs) & set(old) if not same_version(old[k], docs[k]) or k in updated_extra)
        gone = []
        pending = state["pending_removals"]
        merged = dict(docs)
        for key in docs:
            pending.pop(key, None)
        for key in sorted(set(old)-set(docs)):
            count = pending.get(key, 0)+1
            if count >= config.confirmations:
                gone.append(key)
                pending.pop(key, None)
                state["metadata_checked"].pop(key, None)
            else:
                pending[key] = count
                merged[key] = old[key]  # Se conserva hasta confirmación.
        if new_keys:
            sections.append(("🆕 <b>Documentos nuevos</b>", [link(docs[k], config) for k in new_keys]))
        if upd_keys:
            sections.append(("🔄 <b>Documentos actualizados</b>", [link(docs[k], config) for k in upd_keys]))
        if gone:
            sections.append(("🗑 <b>Documentos retirados</b>", [f"• {escape(old[k]['label'][:400])}" for k in gone]))
        if not config.check_text or state["text_hash"] is None:
            state.update(text_hash=text_hash, pending_hash=None, pending_text_count=0)
        elif text_hash == state["text_hash"]:
            state.update(pending_hash=None, pending_text_count=0)
        else:
            if state["pending_hash"] == text_hash:
                state["pending_text_count"] += 1
            else:
                state.update(pending_hash=text_hash, pending_text_count=1)
            if state["pending_text_count"] >= config.confirmations:
                state.update(text_hash=text_hash, pending_hash=None, pending_text_count=0)
                sections.append(("ℹ️ <b>El texto de la convocatoria ha cambiado</b>",
                                 ["Consulte la página oficial para revisar fechas, plazos y avisos."]))
        state["docs"] = merged
    if sections:
        state["outbox"].extend(build_messages(config, sections))
    LOG.info("Detectados %d documentos; %d retiradas pendientes; %d mensajes pendientes", len(docs), len(state["pending_removals"]), len(state["outbox"]))


def send_telegram(message, config, sleep=time.sleep):
    if not config.token or not config.chat_id:
        raise MonitorError("Faltan las credenciales de Telegram")
    if telegram_units(message) > 3800:
        raise MonitorError("Mensaje demasiado largo en la cola")
    data = {"chat_id": config.chat_id, "text": message, "parse_mode": "HTML", "disable_web_page_preview": "true"}
    if config.thread_id:
        data["message_thread_id"] = config.thread_id
    url = f"https://api.telegram.org/bot{config.token}/sendMessage"
    encoded = urllib.parse.urlencode(data).encode()
    for i in range(3):
        wait = 3 * (i+1)
        try:
            with open_url(url, ("api.telegram.org",), 15, method="POST", data=encoded) as r:
                result = json.loads(r.read(256*1024).decode("utf-8"))
                if result.get("ok") is True:
                    return
                raise MonitorError("Telegram devolvió una respuesta no válida")
        except urllib.error.HTTPError as exc:
            code = exc.code
            if not retryable_http(code):
                raise MonitorError(f"Telegram HTTP {code}; aviso conservado") from None
            wait = retry_after(exc.headers.get("Retry-After"), wait)
            if code == 429:
                try:
                    body = json.loads(exc.read(65536))
                    wait = max(wait, int(body.get("parameters", {}).get("retry_after", wait)))
                except (OSError, ValueError, TypeError, AttributeError):
                    pass
            LOG.warning("Telegram intento %d/3: HTTP %d", i+1, code)
        except (OSError, ValueError, AttributeError, http.client.HTTPException, MonitorError) as exc:
            LOG.warning("Telegram intento %d/3: %s", i+1, safe_error(exc))
        if i < 2 and wait <= 30:
            sleep(wait)
        else:
            break
    raise MonitorError("No se pudo confirmar la entrega en Telegram; se reintentará")


def drain_outbox(state, config, sender=send_telegram, saver=save_state, max_messages=5):
    sent = 0
    while state["outbox"] and sent < max_messages:
        sender(state["outbox"][0], config)
        state["outbox"].pop(0)
        saver(config, state)
        sent += 1
    return sent


def summary(state, dry_run, failed):
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"## Monitor ADIF\n\n- Fecha UTC: {utcnow()}\n- Modo: {'prueba' if dry_run else 'real'}\n"
                    f"- Documentos en referencia: {len(state['docs'])}\n- Fallos consecutivos de lectura: {state['fail_count']}\n"
                    f"- Retiradas pendientes: {len(state['pending_removals'])}\n- Mensajes pendientes: {len(state['outbox'])}\n"
                    f"- Resultado: {'error' if failed else 'completado (véase contador de lectura)'}\n")
    except OSError:
        LOG.warning("No se pudo escribir el resumen de ejecución")


def run(config, dry_run=False, collect_only=False):
    state = load_state(config)
    if not dry_run and (not config.token or not config.chat_id):
        raise MonitorError("Configuración Telegram incompleta; utilice --dry-run para pruebas")
    failed = False
    try:
        docs, text_hash = fetch_page(config)
        apply_snapshot(state, docs, text_hash, config, verify=not dry_run)
    except MonitorError as exc:
        failed = record_failure(state, config, safe_error(exc))
    if dry_run:
        for message in state["outbox"]:
            print("--- SIMULACIÓN: no se envía ni se guarda ---\n" + message)
    else:
        save_state(config, state)  # La cola y la referencia se persisten antes de notificar.
        if not collect_only:
            try:
                sent = drain_outbox(state, config)
                LOG.info("Avisos enviados: %d; pendientes: %d", sent, len(state["outbox"]))
            except MonitorError as exc:
                LOG.error("%s", safe_error(exc))
                failed = True
    summary(state, dry_run, failed)
    return int(failed)


def deliver_only(config):
    """Entrega una cola ya guardada sin consultar ADIF (paso separado en Actions)."""
    if not config.token or not config.chat_id:
        raise MonitorError("Configuración Telegram incompleta")
    state = load_state(config)
    failed = False
    try:
        sent = drain_outbox(state, config)
        LOG.info("Avisos enviados: %d; pendientes: %d", sent, len(state["outbox"]))
    except MonitorError as exc:
        LOG.error("%s", safe_error(exc))
        failed = True
    summary(state, False, failed)
    return int(failed)


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="No modifica el estado ni contacta con Telegram")
    mode.add_argument("--collect-only", action="store_true", help="Consulta ADIF y guarda la cola, sin enviar")
    mode.add_argument("--deliver-only", action="store_true", help="Entrega avisos ya guardados, sin consultar ADIF")
    args = parser.parse_args(argv)
    try:
        config = Config.from_env()
        if config.require_telegram and not args.dry_run and (not config.token or not config.chat_id):
            raise MonitorError("Faltan TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID en GitHub Secrets")
        if args.deliver_only:
            return deliver_only(config)
        dry_run = args.dry_run or (not config.token and not config.require_telegram and not args.collect_only)
        return run(config, dry_run=dry_run, collect_only=args.collect_only)
    except (OSError, MonitorError) as exc:
        LOG.error("%s", safe_error(exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
