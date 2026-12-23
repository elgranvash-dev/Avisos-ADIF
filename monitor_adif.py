#!/usr/bin/env python3
"""Vigila la página oficial de ADIF (PNI26/01 Personal Operativo) y avisa por Telegram.

Avisa de: documentos nuevos, documentos actualizados, documentos retirados
y cambios en el texto de la página. Solo usa la librería estándar de Python.

Variables de entorno:
  TELEGRAM_BOT_TOKEN   (obligatoria) token que te da @BotFather
  TELEGRAM_CHAT_ID     (obligatoria) id del grupo, p. ej. -1001234567890
  TELEGRAM_THREAD_ID   (opcional)    id del tema (foro) donde publicar
  PAGE_URL             (opcional)    página a vigilar
  CHECK_TEXT           (opcional)    "1" (por defecto) o "0" para no vigilar el texto
  STATE_FILE           (opcional)    por defecto state.json
Si falta TELEGRAM_BOT_TOKEN, el script funciona en modo prueba e imprime los avisos.
"""
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from html.parser import HTMLParser

PAGE_URL = os.environ.get("PAGE_URL", "https://www.adif.es/w/pni26-01-personal-operativo")
CHECK_TEXT = os.environ.get("CHECK_TEXT", "1") == "1"
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
MAX_FAILS = int(os.environ.get("MAX_FAILS", "6"))  # revisiones seguidas fallidas antes de marcar error
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
THREAD_ID = os.environ.get("TELEGRAM_THREAD_ID", "")
UA = "Mozilla/5.0 (compatible; MonitorConvocatoria/1.0)"
TITLE = "ADIF · PNI26/01 Personal Operativo"


class Page(HTMLParser):
    """Recoge los enlaces a /documents/ y el texto visible."""

    def __init__(self, base):
        super().__init__(convert_charrefs=True)
        self.base = base
        self.skip = 0
        self.text = []
        self.links = []          # (href, texto)
        self._href = None
        self._label = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self.skip += 1
        if tag == "a":
            href = dict(attrs).get("href") or ""
            self._href = urllib.parse.urljoin(self.base, href)
            self._label = []

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript") and self.skip:
            self.skip -= 1
        if tag == "a" and self._href is not None:
            self.links.append((self._href, " ".join("".join(self._label).split())))
            self._href = None

    def handle_data(self, data):
        if self.skip:
            return
        self.text.append(data)
        if self._href is not None:
            self._label.append(data)


def fetch(url, attempts=3):
    """Descarga la página con reintentos (ADIF falla a veces de forma puntual)."""
    last = None
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "es-ES,es;q=0.9"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read().decode("utf-8", errors="replace")
        except Exception as e:
            last = e
            print(f"Intento {i + 1}/{attempts} fallido: {e}", file=sys.stderr)
            if i < attempts - 1:
                time.sleep(15 * (i + 1))
    raise last


def analyse(raw):
    p = Page(PAGE_URL)
    p.feed(raw)
    docs = {}
    for href, label in p.links:
        parts = urllib.parse.urlsplit(href)
        if "/documents/" not in parts.path:
            continue
        path = urllib.parse.unquote(parts.path)
        t = urllib.parse.parse_qs(parts.query).get("t", [""])[0]
        # Los enlaces de ADIF son .../nombre.pdf/<uuid>?t=<marca>; la clave ignora uuid y marca
        key = re.sub(r"/[0-9a-fA-F\-]{36}$", "", path)
        m = re.search(r"/([^/]+?)\.pdf", path, re.I)
        name = (m.group(1) if m else path.rsplit("/", 1)[-1]).replace("+", " ")
        docs[key] = {"label": name, "t": t, "href": href}
    text = " ".join(" ".join(p.text).split())
    return docs, hashlib.sha256(text.encode()).hexdigest()


def send(text):
    if not TOKEN:
        print("---- AVISO (modo prueba) ----\n" + text + "\n")
        return
    data = {"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true"}
    if THREAD_ID:
        data["message_thread_id"] = THREAD_ID
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage",
        data=urllib.parse.urlencode(data).encode(),
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        if not json.load(r).get("ok"):
            raise RuntimeError("Telegram rechazó el mensaje")


def link(d):
    return f'• <a href="{html.escape(d["href"], quote=True)}">{html.escape(d["label"])}</a>'


def send_chunks(header, sections, footer=""):
    """sections: lista de (titulo, [lineas]). Parte en mensajes de <3800 caracteres."""
    msgs, cur = [], header
    for title, lines in sections:
        block = f"\n\n{title}"
        if len(cur) + len(block) > 3800:
            msgs.append(cur); cur = header
        cur += block
        for ln in lines:
            if len(cur) + len(ln) + 1 > 3800:
                msgs.append(cur); cur = header + f"\n\n{title} (cont.)"
            cur += "\n" + ln
    msgs.append(cur)
    msgs[-1] += footer
    for m in msgs:
        send(m)


def main():
    state = None
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)

    def fallo(motivo):
        """Fallo de lectura: se tolera hasta MAX_FAILS revisiones seguidas; luego se marca en rojo."""
        print(f"AVISO: {motivo}", file=sys.stderr)
        if state is None:
            return 1  # primera vez: no hay punto de partida
        state["fail_count"] = state.get("fail_count", 0) + 1
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)
        if state["fail_count"] >= MAX_FAILS:
            print(f"ERROR: {state['fail_count']} revisiones seguidas sin poder leer la página.", file=sys.stderr)
            return 1
        return 0

    try:
        docs, text_hash = analyse(fetch(PAGE_URL))
    except Exception as e:
        return fallo(f"no se pudo leer la página: {e}")

    footer = f'\n\n🔗 <a href="{html.escape(PAGE_URL, quote=True)}">Página oficial</a>'

    if state is None:
        send(f"✅ <b>{TITLE}</b>\nVigilancia activada. Documentos detectados ahora: {len(docs)}. "
             f"Os avisaré cuando haya cambios.{footer}")
        state = {"docs": docs, "text_hash": text_hash, "pending_hash": None}
    else:
        old = state["docs"]
        if not docs and old:
            return fallo("la página no devolvió ningún documento (¿mantenimiento o bloqueo?)")
        state["fail_count"] = 0

        new = [d for k, d in docs.items() if k not in old]
        gone = [o for k, o in old.items() if k not in docs]
        upd = [d for k, d in docs.items() if k in old and d["t"] != old[k]["t"]]

        sections = []
        if new:
            sections.append(("🆕 <b>Documentos nuevos</b>", [link(d) for d in new]))
        if upd:
            sections.append(("🔄 <b>Documentos actualizados</b>", [link(d) for d in upd]))
        if gone:
            sections.append(("🗑 <b>Documentos retirados</b>",
                             [f"• {html.escape(o['label'])}" for o in gone]))

        text_alert = False
        if CHECK_TEXT and text_hash != state.get("text_hash"):
            # Antirruido: el cambio de texto debe repetirse en dos revisiones seguidas
            if state.get("pending_hash") == text_hash:
                text_alert = True
                state["text_hash"], state["pending_hash"] = text_hash, None
            else:
                state["pending_hash"] = text_hash
        else:
            state["pending_hash"] = None

        if text_alert and not sections:
            sections.append(("ℹ️ <b>El texto de la página ha cambiado</b>\nRevísala por si hay novedades "
                             "(estado, fechas, avisos).", []))

        if sections:
            send_chunks(f"🚨 <b>{TITLE}</b>", sections, footer)
        state["docs"] = docs

    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
