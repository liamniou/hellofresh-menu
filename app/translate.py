"""Swedish -> Russian translation through an OpenAI-compatible LLM endpoint, cached on disk."""
import hashlib
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

log = logging.getLogger("tr")

SYSTEM = (
    "Ты профессиональный кулинарный переводчик со шведского на русский. "
    "Переводи естественно, как в русской кулинарной книге. Сохраняй числа, температуры, "
    "время и количества. Шведские меры: msk = ст. л., tsk = ч. л., krm = щепотка (1 мл), dl = дл. "
    "Названия брендов и общепринятые названия блюд (udon, pak choi, katsu, naan и т. п.) "
    "передавай привычной русской транскрипцией. Отвечай ТОЛЬКО валидным JSON той же структуры, "
    "что и вход, без комментариев."
)


class Translator:
    def __init__(self, state_dir, base_url, model, api_key=None, concurrency=4):
        self.dir = os.path.join(state_dir, "translations")
        os.makedirs(self.dir, exist_ok=True)
        self.glossary_path = os.path.join(state_dir, "glossary.json")
        self.glossary = self._load(self.glossary_path) or {}
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.concurrency = concurrency
        self.lock = threading.Lock()
        self.calls = 0

    @staticmethod
    def _load(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return None

    @staticmethod
    def _save(path, data):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)

    def _llm(self, payload, instruction):
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        body = {
            "model": self.model,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": instruction + "\n\n" + json.dumps(payload, ensure_ascii=False)},
            ],
        }
        last = None
        for attempt in range(4):
            try:
                r = requests.post(f"{self.base_url}/chat/completions", json=body, headers=headers, timeout=180)
                r.raise_for_status()
                text = r.json()["choices"][0]["message"]["content"].strip()
                text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
                with self.lock:
                    self.calls += 1
                return json.loads(text)
            except Exception as e:
                last = e
                time.sleep(5 * (attempt + 1))
        raise RuntimeError(f"LLM failed: {last}")

    # ---------- short terms (ingredients, tags, allergens, ...) ----------
    def terms(self, terms):
        todo = sorted({t for t in terms if t and t.strip() and t not in self.glossary})
        if not todo:
            return
        log.info("translating %d glossary terms", len(todo))
        chunks = [todo[i:i + 60] for i in range(0, len(todo), 60)]

        def work(chunk):
            try:
                res = self._llm({t: "" for t in chunk},
                                "Заполни значения переводом ключей (кулинарные термины, ингредиенты, "
                                "посуда, аллергены, теги меню). Ключи не меняй.")
            except Exception as e:
                log.warning("glossary chunk failed: %s", e)
                return
            with self.lock:
                for t in chunk:
                    v = res.get(t)
                    if isinstance(v, str) and v.strip():
                        self.glossary[t] = v.strip()

        with ThreadPoolExecutor(self.concurrency) as ex:
            list(ex.map(work, chunks))
        self._save(self.glossary_path, self.glossary)

    def term(self, t):
        return self.glossary.get(t, t) if t else t

    # ---------- full recipes ----------
    def recipe(self, src):
        """src: {name, headline, description, steps:[str]} -> same shape in Russian, or None."""
        key = hashlib.sha1(json.dumps(src, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:20]
        path = os.path.join(self.dir, f"{key}.json")
        cached = self._load(path)
        if cached:
            return cached
        for _ in range(2):
            try:
                res = self._llm(src, "Переведи значения этого JSON с шведского на русский. "
                                     "Массив steps должен содержать столько же элементов, переносы строк сохрани.")
            except Exception as e:
                log.warning("recipe %r: %s", src.get("name"), e)
                return None
            steps = res.get("steps") or []
            if (isinstance(res.get("name"), str) and len(steps) == len(src["steps"])
                    and all(isinstance(s, str) for s in steps)):
                out = {k: res.get(k) or src[k] for k in ("name", "headline", "description")}
                out["steps"] = steps
                self._save(path, out)
                return out
            log.warning("recipe %r: malformed translation, retrying", src.get("name"))
        return None

    def recipes(self, sources):
        with ThreadPoolExecutor(self.concurrency) as ex:
            return list(ex.map(self.recipe, sources))

    # ---------- inline ingredient markers in steps ----------
    MARK = re.compile(r"\[\[i(\d+)(\*?)\|([^\[\]|]+)\]\]")
    ANNOTATE_VERSION = 1

    def annotate(self, ingredients, steps):
        """Wrap the first use of each ingredient in the Russian steps as [[i<k>|text]] ([[i<k>*|text]]
        when only part of it is used). Returns annotated steps, or None if the LLM altered the text."""
        if not ingredients or not steps:
            return None
        src = {"v": self.ANNOTATE_VERSION, "ingredients": ingredients, "steps": steps}
        key = hashlib.sha1(json.dumps(src, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:20]
        path = os.path.join(self.dir, f"ann_{key}.json")
        cached = self._load(path)
        if cached:
            return cached["steps"]
        payload = {"ingredients": {f"i{k}": n for k, n in enumerate(ingredients)}, "steps": steps}
        instruction = (
            "Это шаги рецепта на русском и список ингредиентов с ключами. Найди в шагах место, где каждый "
            "ингредиент используется впервые, и оберни это упоминание (одно-два слова, в той форме, как в тексте) "
            "разметкой [[КЛЮЧ|текст]], например «Натрите [[i3|морковь]]». Если в этом месте используется только "
            "часть ингредиента (половина, часть, 1 ст. л. из пачки и т. п.), добавь звёздочку: [[i3*|морковь]]. "
            "Каждый ключ — не больше одного раза на весь рецепт. Не размечай слова, которые не относятся к "
            "ингредиенту из списка, и места, где количество уже указано в тексте. Больше НИЧЕГО в тексте не меняй: "
            "ни слова, ни пунктуацию, ни переносы строк. Верни JSON {\"steps\": [...]} с тем же числом элементов."
        )
        for _ in range(2):
            try:
                res = self._llm(payload, instruction)
            except Exception as e:
                log.warning("annotate: %s", e)
                return None
            out = res.get("steps") if isinstance(res, dict) else None
            if isinstance(out, list) and len(out) == len(steps) and all(isinstance(x, str) for x in out):
                out = self._clean_marks(out, len(ingredients))
                norm = lambda x: re.sub(r"\s+", " ", x).strip()
                if all(norm(self.MARK.sub(r"\3", a)) == norm(b) for a, b in zip(out, steps)):
                    self._save(path, {"steps": out})
                    return out
            log.warning("annotate: LLM changed the text, retrying")
        return None

    def _clean_marks(self, steps, n):
        """Drop markers with unknown keys and repeated keys (first use across the whole recipe wins)."""
        seen = set()

        def fix(m):
            k = int(m.group(1))
            if k >= n or k in seen:
                return m.group(3)
            seen.add(k)
            return m.group(0)
        return [self.MARK.sub(fix, x) for x in steps]

    def annotate_many(self, jobs):
        with ThreadPoolExecutor(self.concurrency) as ex:
            return list(ex.map(lambda j: self.annotate(*j), jobs))
