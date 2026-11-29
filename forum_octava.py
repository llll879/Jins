# -*- coding: utf-8 -*-
"""
OctavApi — ИИ-провайдер (OpenAI-совместимый API, https://octavapi.site/v1). По умолчанию — модель DeepSeek.

Подключается из forum.py (install) и используется там, где раньше был только Gemini:
  • ИИ «Поддержки» в чатах форума (support.py → _gemini_text),
  • исправление запросов в поиске музыки (forum.py → _gemini_json).
Сначала отвечает Octava; если она не настроена или не ответила — работает прежний Gemini (если у него есть ключ).

Настройка (переменные окружения, см. .env.example):
  OCTAVA_API_KEY    ключ из кабинета octavapi.site → «Ключи» (НЕ промокод). Без него Octava выключена.
  OCTAVA_BASE_URL   по умолчанию https://octavapi.site/v1
  OCTAVA_MODELS     ID моделей через запятую из раздела «Модели» (первая — основная, остальные — запасные).
                    Если не задано — сервер сам спросит GET /v1/models и возьмёт модели, в названии которых есть OCTAVA_PREFER.
  OCTAVA_PREFER     подстрока для автоподбора, по умолчанию «deepseek» (модели «reasoner/r1/think» — в конец очереди)
  OCTAVA_DISABLE=1  выключить принудительно

Ключ живёт только на сервере: приложение (forum.html) ходит на ваш сервер, а не на Octava напрямую.
Проверка: владелец форума открывает GET /forum/api/ai/status (добавьте ?test=1 — сервер сделает пробный запрос на пару токенов).

Коды ошибок Octava (из кабинета): 401/2001 — ключ не принят или отозван; 2000 — неверный ID модели; 5002/5003 — временная
перегрузка (повторяем).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import time

log = logging.getLogger("jins.octava")

RETRY_HTTP = {408, 425, 429, 500, 502, 503, 504}
RETRY_CODES = {5002, 5003}
BAD_MODEL_CODES = {2000}
AUTH_CODES = {2001}
REASONING_RE = re.compile(r"(r1|reason|think)", re.I)

_down_until = 0.0             # «автомат»: после провала всех моделей пару секунд не мучаем сервер
_sem = None
_disc = {"t": 0.0, "ids": []}  # автоподбор моделей: кэш на час
_bad: dict = {}               # model -> до какого времени не использовать (ошибка 2000)
_own_session = None


# ============================================================================ настройки
def key():
    return os.environ.get("OCTAVA_API_KEY", "").strip()


def base():
    return (os.environ.get("OCTAVA_BASE_URL") or "https://octavapi.site/v1").strip().rstrip("/")


def enabled():
    return bool(key()) and os.environ.get("OCTAVA_DISABLE", "").strip() != "1"


def configured_models():
    raw = os.environ.get("OCTAVA_MODELS") or os.environ.get("OCTAVA_MODEL") or ""
    return [m.strip() for m in raw.split(",") if m.strip()]


def prefer():
    return (os.environ.get("OCTAVA_PREFER") or "deepseek").strip().lower()


# ============================================================================ чистые функции (покрыты тестами)
def rank_models(ids, pref):
    """Из списка ID берём подходящие под pref; обычные чат-модели впереди, «размышляющие» (медленные) в конце."""
    out = [i for i in ids if isinstance(i, str) and pref in i.lower()]
    return sorted(out, key=lambda i: 1 if REASONING_RE.search(i) else 0)       # sorted устойчива: порядок кабинета сохраняется


def from_gemini(contents):
    """[{'role': 'user'|'model', 'parts': [{'text': …}]}] → сообщения OpenAI."""
    msgs = []
    for c in contents or []:
        txt = "".join(p.get("text", "") for p in (c.get("parts") or []) if isinstance(p, dict)).strip()
        if txt:
            msgs.append({"role": "assistant" if c.get("role") == "model" else "user", "content": txt})
    return msgs


def err_code(data):
    """Внутренний код ошибки Octava (2000/2001/5002…) из тела ответа, если он там есть."""
    if not isinstance(data, dict):
        return 0
    e = data.get("error")
    cands = [data.get("code")]
    if isinstance(e, dict):
        cands += [e.get("code"), e.get("type")]
    for v in cands:
        try:
            return int(v)
        except (TypeError, ValueError):
            continue
    return 0


def reply_text(data):
    """Текст ответа из chat/completions. Блоки <think>…</think> и reasoning_content в ответ не попадают."""
    try:
        m = data["choices"][0]["message"]
        txt = m.get("content") or ""
        if isinstance(txt, list):
            txt = "".join(p.get("text", "") for p in txt if isinstance(p, dict))
    except Exception:
        return ""
    txt = re.sub(r"<think>.*?</think>", "", txt, flags=re.S | re.I)
    return txt.strip()


def parse_json(txt):
    txt = re.sub(r"^```(?:json)?|```$", "", (txt or "").strip(), flags=re.M).strip()
    try:
        obj = json.loads(txt)
    except Exception:
        m = re.search(r"\{.*\}", txt, flags=re.S)
        try:
            obj = json.loads(m.group(0)) if m else None
        except Exception:
            obj = None
    return obj if isinstance(obj, dict) else None


# ============================================================================ сеть
def _aio():
    try:
        from aiohttp import ClientError, ClientTimeout
        return ClientError, ClientTimeout
    except Exception:                                    # в тестах без aiohttp
        return OSError, (lambda total=None: total)


def _session(session):
    global _own_session
    if session is not None:
        return session
    if _own_session is None or getattr(_own_session, "closed", False):
        from aiohttp import ClientSession
        _own_session = ClientSession()
    return _own_session


def _headers():
    return {"Authorization": "Bearer " + key(), "Content-Type": "application/json"}


async def list_models(session=None, force=False):
    """ID моделей из GET /v1/models (кэш на час). Пустой список — если ключ не принят или сервер недоступен."""
    if not enabled():
        return []
    if not force and _disc["ids"] and time.time() - _disc["t"] < 3600:
        return list(_disc["ids"])
    CE, CT = _aio()
    try:
        async with _session(session).get(base() + "/models", headers=_headers(), timeout=CT(total=12)) as r:
            data = await r.json(content_type=None)
            if r.status != 200:
                log.warning("octava /models status %s code %s", r.status, err_code(data))
                return []
    except (asyncio.TimeoutError, CE) as e:
        log.warning("octava /models network error: %s", e)
        return []
    ids = [m.get("id") for m in (data.get("data") or []) if isinstance(m, dict)] if isinstance(data, dict) else []
    ids = [i for i in ids if isinstance(i, str)]
    if ids:
        _disc.update(t=time.time(), ids=ids)
    return ids


async def pick_models(session=None):
    """Очередь моделей: из OCTAVA_MODELS, иначе автоподбор. Отвергнутые (ошибка 2000) временно пропускаются."""
    ms = configured_models() or rank_models(await list_models(session), prefer())
    now = time.monotonic()
    return [m for m in ms if _bad.get(m, 0) < now]


async def chat(messages, system=None, *, temperature=0.3, max_tokens=1200, json_mode=False, budget=45.0, per_try=25.0, session=None):
    """Ответ модели обычным текстом или None (не настроено / не ответила). Ничего не бросает."""
    global _down_until, _sem
    if not enabled() or time.monotonic() < _down_until or not messages:
        return None
    if _sem is None:
        _sem = asyncio.Semaphore(4)
    models = await pick_models(session)
    if not models:
        if not configured_models():
            log.warning("octava: нет моделей с «%s» в названии — задайте OCTAVA_MODELS (ID из раздела «Модели»)", prefer())
        return None
    CE, CT = _aio()
    msgs = list(messages)
    if system:
        if json_mode and "json" not in (system + json.dumps(messages, ensure_ascii=False)).lower():
            system += "\nОтвет — строго один JSON-объект."
        msgs = [{"role": "system", "content": system}] + msgs
    deadline = time.monotonic() + budget
    async with _sem:
        for model in models:
            use_json = json_mode
            for attempt in range(3):
                left = deadline - time.monotonic()
                if left < 1.5:
                    break
                body = {"model": model, "messages": msgs, "temperature": temperature, "max_tokens": max_tokens, "stream": False}
                if use_json:
                    body["response_format"] = {"type": "json_object"}
                try:
                    async with _session(session).post(base() + "/chat/completions", json=body, headers=_headers(),
                                                      timeout=CT(total=min(per_try, left))) as r:
                        status = r.status
                        try:
                            data = await r.json(content_type=None)
                        except Exception:
                            data = None
                        code = err_code(data) if status != 200 else 0
                        if status == 200:
                            txt = reply_text(data)
                            if txt:
                                return txt
                            log.warning("octava %s: пустой ответ", model)
                            break
                        if status == 400 and use_json and code not in BAD_MODEL_CODES:
                            use_json = False                      # шлюз не знает response_format — повтор без него
                            continue
                        if status in (401, 403) or code in AUTH_CODES:
                            log.error("octava: ключ не принят (HTTP %s, код %s) — проверьте OCTAVA_API_KEY (нужен ключ из «Ключей», не промокод)", status, code)
                            _down_until = time.monotonic() + 300
                            return None
                        if status == 402:
                            log.error("octava: закончились токены на балансе (HTTP 402)")
                            _down_until = time.monotonic() + 300
                            return None
                        if code in BAD_MODEL_CODES or status == 404:
                            log.warning("octava: модель %s не принята (HTTP %s, код %s) — пропускаю на час", model, status, code)
                            _bad[model] = time.monotonic() + 3600
                            break
                        if status in RETRY_HTTP or code in RETRY_CODES:
                            wait = min(1.5 * (2 ** attempt), 6) + random.random()
                            log.warning("octava %s: HTTP %s код %s, повтор через %.1f с", model, status, code, wait)
                            await asyncio.sleep(min(wait, max(0, deadline - time.monotonic() - 1)))
                            continue
                        log.warning("octava %s: HTTP %s код %s", model, status, code)
                        break
                except (asyncio.TimeoutError, CE) as e:
                    log.warning("octava %s: сеть: %s", model, e)
                    await asyncio.sleep(min(1 + attempt, max(0, deadline - time.monotonic() - 1)))
    _down_until = time.monotonic() + 20
    return None


async def chat_json(system, user, *, budget=12.0, max_tokens=700, temperature=0.2, session=None):
    """Ответ-объект JSON или None."""
    txt = await chat([{"role": "user", "content": user}], system, temperature=temperature, max_tokens=max_tokens,
                     json_mode=True, budget=budget, per_try=9.0, session=session)
    return parse_json(txt) if txt else None


# ============================================================================ статус для владельца
def install(r, A):
    import forum as F

    @F.api
    async def a_ai_status(request):
        bmod = F.bm
        if request["fuid"] != int(bmod.OWNER_ID):
            raise F.FErr(403, "forbidden", "Только для владельца")
        sess = getattr(bmod, "HTTP", None)
        info = {"enabled": enabled(), "base": base(), "key_set": bool(key()), "configured": configured_models(), "prefer": prefer()}
        if enabled():
            avail = await list_models(sess, force=True)
            info["available"] = avail[:200]
            info["queue"] = await pick_models(sess)
            if request.query.get("test") == "1":
                global _down_until
                _down_until = 0.0
                t0 = time.monotonic()
                out = await chat([{"role": "user", "content": "Ответь одним словом: ок"}], max_tokens=8, budget=20, session=sess)
                info["test"] = {"ok": bool(out), "reply": (out or "")[:80], "sec": round(time.monotonic() - t0, 2)}
        return F.J(info)

    r.add_get(A + "/ai/status", a_ai_status)
