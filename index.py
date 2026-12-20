# -*- coding: utf-8 -*-
"""
Обновлятор полки UnderMind.

Раз в сутки (по таймеру Yandex Cloud Functions) берёт новые посты из открытой
веб-версии канала https://t.me/s/qm_undermind и дописывает их на полку
в Object Storage:
  undermind/index.json        — новая запись в начало списка, пересчёт счётчиков;
  undermind/texts/<год>.json  — полный текст поста;
  undermind/latest.json       — 12 последних постов для главной;
  undermind/report.json       — отчёт: что добавлено, что склеено, что пропущено.

Ничего не скрывает сам: служебные на вид посты публикуются, но помечаются в отчёте.
Скрыть пост можно, вписав его номер в undermind/hide.json (список чисел).

Запуск:
  в облаке — обработчик index.handler; у функции должен быть сервисный аккаунт
  с ролью storage.editor на бакет. Ключи не нужны: берётся IAM-токен функции.
  Переменные окружения: BUCKET (обязательно), PREFIX (по умолчанию undermind/).
  локально для проверки — python3 index.py <папка-копия-полки>
"""
import gzip
import html
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

CHANNEL = 'qm_undermind'
MSK = timezone(timedelta(hours=3))
LATEST_N = 12
EXCERPT = 258        # длина начала текста в карточке
EXCERPT_TITLED = 200  # если у поста есть заголовок
UA = 'Mozilla/5.0 (compatible; undermind-shelf/1.0)'


# ---------------------------------------------------------------- хранилище

class Store:
    """Чтение и запись файлов полки: в бакете или в локальной папке."""

    def __init__(self, bucket=None, prefix='undermind/', token=None, local_dir=None):
        self.bucket, self.prefix, self.token, self.local = bucket, prefix, token, local_dir

    def get(self, name):
        if self.local:
            p = os.path.join(self.local, name)
            if not os.path.exists(p):
                return None
            with open(p, 'rb') as f:
                data = f.read()
        else:
            req = urllib.request.Request(self._url(name), headers=self._auth())
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = r.read()
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None
                raise
        if data[:2] == b'\x1f\x8b':
            data = gzip.decompress(data)
        return json.loads(data.decode('utf-8-sig'))

    def put(self, name, obj, max_age=300):
        body = json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        if self.local:
            p = os.path.join(self.local, name)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, 'wb') as f:
                f.write(body)
            return
        headers = {}
        headers.update({'Content-Type': 'application/json; charset=utf-8',
                        'Cache-Control': 'public, max-age=%d' % max_age,
                        'Content-Encoding': 'gzip'})
        data = gzip.compress(body)
        for auth in self._auth_variants():
            h = dict(headers)
            h.update(auth)
            req = urllib.request.Request(self._url(name), data=data, headers=h, method='PUT')
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    r.read()
                return
            except urllib.error.HTTPError as e:
                if e.code not in (401, 403):
                    raise
                last = e
        raise last

    def _url(self, name):
        return 'https://storage.yandexcloud.net/%s/%s%s' % (self.bucket, self.prefix, name)

    def _auth(self):
        return {}  # файлы полки открыты на чтение, для GET токен не нужен

    def _auth_variants(self):
        # IAM-токен функции. В документации Object Storage имя заголовка не указано явно,
        # поэтому пробуем оба принятых в Yandex Cloud способа.
        if not self.token:
            return [{}]
        return [{'Authorization': 'Bearer ' + self.token}, {'X-YaCloud-SubjectToken': self.token}]


# ---------------------------------------------------------------- канал

def fetch(url):
    req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept-Language': 'ru'})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode('utf-8', 'replace')


def html_to_text(raw):
    def link(m):
        href, text = html.unescape(m.group(1)), m.group(2)
        plain = re.sub(r'<[^>]+>', '', text)
        if href.startswith('http') and html.unescape(plain).strip() not in (href, href.split('://', 1)[-1]):
            return '%s (%s)' % (text, href)
        return text
    s = re.sub(r'<a [^>]*href="([^"]+)"[^>]*>(.*?)</a>', link, raw, flags=re.S)
    s = re.sub(r'<br\s*/?>', '\n', s)
    s = re.sub(r'<[^>]+>', '', s)
    s = html.unescape(s).replace('\xa0', ' ')
    s = re.sub(r'\n*\s*Please open Telegram to view this post\s*\n\s*VIEW IN TELEGRAM\s*\([^)]+\)\s*', '', s, flags=re.I)
    s = '\n'.join(line.rstrip() for line in s.split('\n'))
    return re.sub(r'\n{4,}', '\n\n\n', s).strip()


def parse_page(page):
    """Список сообщений страницы: номер, время, текст, есть ли вложения, служебное ли."""
    out = []
    for block in re.split(r'(?=<div class="tgme_widget_message_wrap)', page)[1:]:
        m = re.search(r'data-post="%s/(\d+)"' % CHANNEL, block)
        if not m:
            continue
        t = re.search(r'<time[^>]+datetime="([^"]+)"', block)
        txt = re.search(r'<div class="tgme_widget_message_text js-message_text"[^>]*>(.*?)</div>\s*'
                        r'(?:<div class="tgme_widget_message_(?:footer|reactions|link_preview)|<a class="tgme_widget_message_link_preview)',
                        block, re.S)
        out.append({
            'id': int(m.group(1)),
            'time': datetime.fromisoformat(t.group(1)) if t else None,
            'text': html_to_text(txt.group(1)) if txt else '',
            'media': any('tgme_widget_message_' + k in block for k in
                         ('photo', 'video', 'document', 'voice', 'audio', 'roundvideo', 'sticker', 'poll')),
            'service': 'service_message' in block or ' pinned «' in block[:4000] and not txt,
        })
    return out


def fetch_since(last_seen, max_pages=15):
    """Сообщения новее last_seen плюс несколько предыдущих (для склейки продолжений)."""
    msgs, before = {}, None
    for _ in range(max_pages):
        url = 'https://t.me/s/%s' % CHANNEL + ('?before=%d' % before if before else '')
        page = parse_page(fetch(url))
        if not page:
            break
        for x in page:
            msgs[x['id']] = x
        low = min(x['id'] for x in page)
        if low <= last_seen or (before is not None and low >= before):
            break
        before = low
    return [msgs[k] for k in sorted(msgs)]


# ---------------------------------------------------------------- разбор

QUOTES = '"«“„\''


def is_continuation(prev, cur):
    """Правила склейки из README полки."""
    if not prev or not prev['time'] or not cur['time']:
        return False
    a, b = prev['text'], cur['text']
    if not b or b[0] in QUOTES:
        return False
    gap = (cur['time'] - prev['time']).total_seconds()
    if gap < 0:
        return False
    if b.startswith('Продолжение'):
        return True
    if gap <= 15 * 60 and b[0].islower():
        return True
    if gap <= 2 * 60 and len(a) > 3500:
        return True
    if gap <= 3 * 60 and a.rstrip()[-1:] in (':', ','):
        return True
    return False


def split_title(text):
    """Заголовок — короткая первая строка автора перед основным текстом."""
    first, _, rest = text.partition('\n')
    first = re.sub(r'\s{2,}', ' ', first.strip())
    if (rest.strip() and 3 <= len(first) <= 90 and first[0] not in QUOTES and not first[0].islower()
            and not re.match(r'(Михаил|Здравствуйте|Добр\w+|Привет)', first)):
        return first.rstrip(':').strip(), rest
    return '', text


def excerpt(text, limit=EXCERPT):
    s = re.sub(r'\s+', ' ', text).strip()
    if len(s) <= limit + 2:
        return s
    cut = s[:limit]
    sp = cut.rfind(' ')
    return (cut[:sp] if sp > limit - 40 else cut).rstrip(' ,.;:-') + '…'


# Слова, по которым ставится тип материала (индексы — по index.json, «types»).
TYPE_RULES = [
    ('Отзывы', r'^[%s]|\bотзыв\w*\s+(?:на|за|о|про|приш[её]л|по)\b|забавные отзывы' % QUOTES),
    ('Тестирование', r'тестирован|\bтестов\w*\s+(?:издели|новин|групп|запуск)|\bтест\b'),
    ('Практикум', r'отзыв\w*\s+(?:на|за|о)\s+(?:год\s+)?практикум|практикум\w*\s+(?:—|-)?\s*(?:повыш|дорож|подорож|стоимост|тариф)|(?:год\s+практикума|повыш\w+\s+стоимость\s+вхождения)'),
    ('Самоделки', r'самодел(?:к|ок)'),
    ('Цены и акции', r'\bцен[аыуе]\b|стоимост|скидк|\bакци[яиюей]|\$\d|подорож|тариф'),
    ('Вебинары и эфиры', r'вебинар|\bэфир|потрепал(?:ись|ся)|запись\s+(?:вышла|эфира|разговора|созвона)|мы\s+без\s+плана\s+вообще\s+созвонились'),
    ('Семинары', r'семинар'),
    ('Модули', r'\bмодул'),
    ('Описание', r'\bописани|в\s+данном\s+случае\s+затронулось|очерк\w*\s+по\s+(?:разным\s+)?изделиям'),
    ('Инструкция', r'инструкц|как\s+(?:носить|использовать|работать\s+с|правильно\s+фот(?:ать|ографировать))|достаточно\s+ли\s+одного\s+фото'),
    ('Ответы на вопросы', r'тут\s+(?:ещ[её]\s+)?спросили|полетели\s+вопросы|ещ[её]\s+некоторые\s+вопросы|ответы?\s+на\s+вопросы?'),
    ('Аудиофайлы', r'аудио'),
    ('Чудесный Расклад', r'расклад'),
    ('Трансляционная зарядка', r'трансл[яю]ц\w*\s+заряд|дистанц\w*\s+заряд|тестов\w*\s+заряд|зарядк\w*\s+(?:предмет|издели|кулон|браслет|кольц|вещ|носител|джин|своих|по\s+фото)|предмет\w*\s+на\s+зарядку|заряжаем\w*\s+предмет|оставить\s+зарядк|скидк\w*\s+на\s+заряд|цены?\s+и\s+скидки\s+на\s+[«"]?зарядку'),
]
# Изделия, чьи названия — обычные слова: ищем только рядом со словами «изделие», «самоделка» и т. п.
GENERIC = {'Чудо', 'Любовь', 'Нити', 'Женское', 'Мужское', 'Река', 'Цифры', 'ПК', 'Прото', 'Небо', 'Оздоровительная',
           'Очистительная', 'Перезагрузка подсознания', 'Чрезвычайная ситуация', 'Путь к цели',
           'Кармическое исцеление', 'Изучение языков', 'Потоки времени', 'Другие изделия', 'Браслет Жизни: общие материалы'}
EXTRA_ALIASES = {'Л-ринг': [r'л-?ринг', r'l-?ring'], 'Чудо 2': [r'чуд[оа]\s*-?\s*2'], 'Джин / Джинни': [r'джинн?и?\b'],
                 'АМБ3': [r'амб\s*-?\s*3'], 'Небо2': [r'небо\s*-?\s*2'], 'ПК-Левелс': [r'пк\s*-?\s*левелс'],
                 'Бизнес Коннект': [r'бизнес\s*-?\s*коннект\w*'],
                 'Энергия2 (Э2)': [r'энерги[яи]\s*-?\s*2'], 'Энергия3': [r'энерги[яи]\s*-?\s*3']}
CONTEXT = r'(?:издели\w*|самоделк\w*|кулон\w*|браслет\w*|кольц\w*|модул\w*|трансляци\w*)\s+[«"“]?'

# 5 правил склейки модулей с родительскими изделиями (из ИСТОРИЯ_РЕШЕНИЙ.md).
MODULE_RULES = [
    ('Небо2', ('РПВД', 'Дефрагментатор', 'Баланс', 'Гармония', 'Дверь', 'Исцеление Правое'),
     [r'\bрпвд\b', r'\bдефрагментатор\w*', r'\bисцелени\w*\s+прав\w*',
      CONTEXT + r'(?:баланс\w*|гармони\w*|двер\w*)(?![\w-])']),
    ('ПК-Левелс', ('Барьер', 'М-Сигнал', 'Разблокировка'),
     [r'(?<![\w-])м\s*-?\s*сигнал\w*', CONTEXT + r'(?:барьер\w*|разблокировк\w*)(?![\w-])']),
    ('Матрёшка', ('Кудесник снов',),
     [r'\bкудесник\w*\s+снов\b']),
    ('Северное Сияние', ('Синхронизация полушарий',),
     [r'\bсинхронизаци\w*\s+полушар\w*']),
    ('Панацея', ('Энергия-ПП1',),
     [r'\bэнерги\w*\s*-?\s*пп\s*-?\s*1\b', CONTEXT + r'пп\s*-?\s*1\b']),
]
MODULE_TO_PARENT = {m.lower(): parent for parent, modules, _ in MODULE_RULES for m in modules}
GEMINI_API_BASE = 'https://generativelanguage.googleapis.com/v1beta'
GEMINI_PREFERRED = ('gemini-3.5-flash', 'gemini-flash-latest', 'gemini-3.1-flash-lite', 'gemini-2.5-flash')
_GEMINI_MODEL_CACHE = {}


def resolve_gemini_model(api_key):
    """Автоматически выбирает живую Flash-модель Gemini, доступную этому ключу."""
    if not api_key:
        return None, 'no GEMINI_API_KEY'
    if api_key in _GEMINI_MODEL_CACHE:
        return _GEMINI_MODEL_CACHE[api_key]
    try:
        req = urllib.request.Request(
            GEMINI_API_BASE + '/models',
            headers={'x-goog-api-key': api_key},
            method='GET',
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode('utf-8'))
        available = [
            m['name'].replace('models/', '')
            for m in data.get('models', [])
            if 'generateContent' in (m.get('supportedGenerationMethods') or [])
        ]
        for pref in GEMINI_PREFERRED:
            if pref in available:
                _GEMINI_MODEL_CACHE[api_key] = (pref, None)
                return pref, None
        # Любая актуальная текстовая flash-модель (не image/tts/audio/embedding)
        flash = sorted(
            (n for n in available if 'gemini' in n and 'flash' in n
             and not any(x in n for x in ('image', 'tts', 'audio', 'live', 'embed', 'thinking'))),
            reverse=True,
        )
        if flash:
            _GEMINI_MODEL_CACHE[api_key] = (flash[0], None)
            return flash[0], None
        if available:
            _GEMINI_MODEL_CACHE[api_key] = (available[0], None)
            return available[0], None
        err = 'no generateContent models returned'
    except Exception as e:
        err = '%s: %s' % (type(e).__name__, str(e)[:120])
    _GEMINI_MODEL_CACHE[api_key] = (None, err)
    return None, err


def product_patterns(products):
    pats = []
    for idx, pr in enumerate(products):
        label = pr['label']
        if label in GENERIC:
            core = re.escape(label.split(' / ')[0])
            pats.append((idx, re.compile(CONTEXT + core, re.I)))
            continue
        alts = list(EXTRA_ALIASES.get(label, []))
        for name in label.split(' / '):
            name = re.sub(r'\s*\(.*\)', '', name).strip()
            stem = name[:-1] if len(name) > 4 and name[-1].lower() in 'аяоеиы' else name
            alts.append(re.escape(stem) + r'\w{0,3}')
        pats.append((idx, re.compile(r'(?<![\w-])(?:%s)(?![\w])' % '|'.join(alts), re.I)))
    labels = [pr['label'] for pr in products]
    for parent, _, mod_rxs in MODULE_RULES:
        if parent in labels:
            p_idx = labels.index(parent)
            pats.append((p_idx, re.compile('|'.join(mod_rxs), re.I)))
    return pats


def _dedupe(seq):
    out = []
    for x in seq:
        if x not in out:
            out.append(x)
    return out


def detect_online_translation(text):
    """Определяет, идёт ли речь именно об онлайн-трансляциях в ЛК (/translation), а не о зарядке или оговорке."""
    cleaned = re.sub(
        r'трансл[яю]ционн\w*\s+заряд\w*|заряд\w*\s+трансл[яю]ционн\w*|'
        r'прям\w*\s+трансляци\w*|видео\s*-?\s*трансляци\w*|'
        r'трансляци\w*\s+(?:вебинар|эфир|встреч|на\s+youtube|в\s+youtube|в\s+зум|в\s+zoom)|'
        r'издели\w*/трансляци\w*/самоделк\w*|самодел\w*[-\s]+тест\w*[-\s]+трансляц\w*',
        ' ', text, flags=re.I
    )
    return bool(re.search(r'\bтрансляци[яиюей]\w*\b', cleaned, re.I))


def tag(text, index, prod_pats, prod_to_shop):
    types = [t['label'] for t in index['types']]
    low = text.lower()
    head = low[:500]  # тип смотрим по началу поста, иначе длинные тексты получают всё подряд
    ty = [types.index(name) for name, rx in TYPE_RULES
          if name in types and re.search(rx, text[:400] if rx.startswith('^') else (low if name == 'Трансляционная зарядка' else head), re.M)]
    p = _dedupe(idx for idx, rx in prod_pats if rx.search(text))
    # «Чудо» не ставим, если нашлось только «Чудо 2»
    labels = [x['label'] for x in index['products']]
    if 'Чудо' in labels and 'Чудо 2' in labels:
        c1, c2 = labels.index('Чудо'), labels.index('Чудо 2')
        if c1 in p and c2 in p and not re.search(CONTEXT + r'чуд[оа](?!\s*-?\s*2)', low):
            p.remove(c1)
    if not ty:
        ty = [types.index('Комментарии автора')] if 'Комментарии автора' in types else []
    price_idx = types.index('Цены и акции') if 'Цены и акции' in types else -1
    cat_s = 0
    # Общий прайс-лист или акция на весь каталог — не вываливаем 8+ изделий в теги и ссылки
    if price_idx in ty and len(p) >= 8:
        p = []
        cat_s = 1
    rev = types.index('Отзывы') if 'Отзывы' in types else -1
    tst = types.index('Тестирование') if 'Тестирование' in types else -1
    r = list(p) if rev in ty else []
    tr = list(p) if rev in ty and tst in ty else []
    l = sorted({prod_to_shop[x] for x in p if x in prod_to_shop})
    tz_idx = types.index('Трансляционная зарядка') if 'Трансляционная зарядка' in types else -1
    # Если пост про трансляционную зарядку физ. предметов, НЕ ставим tr_s на мимолётное сравнение с онлайн-трансляциями
    is_tr_s = 0 if tz_idx in ty else (1 if detect_online_translation(text) else 0)
    flags = {'tr_s': is_tr_s, 'cat_s': cat_s}
    return ty, p, r, tr, l, flags


def _build_gemini_prompt(text, type_labels, prod_labels):
    module_lines = '\n'.join(
        '- %s -> %s' % (', '.join(mods), parent)
        for parent, mods, _ in MODULE_RULES
    )
    return (
        'Ты — внимательный редактор и разметчик постов Telegram-канала Quantum Magic (UnderMind).\n'
        'Прочитай пост ЦЕЛИКОМ, пойми его ГЛАВНЫЙ СМЫСЛ и намерение автора, а не просто ищи знакомые слова!\n'
        'Верни ТОЛЬКО валидный JSON.\n\n'
        'Допустимые типы материалов (выбирай ТОЛЬКО точные названия из этого списка):\n'
        + json.dumps(type_labels, ensure_ascii=False) + '\n\n'
        'Допустимые изделия (выбирай ТОЛЬКО точные названия из этого списка):\n'
        + json.dumps(prod_labels, ensure_ascii=False) + '\n\n'
        'Правила склейки модулей с родительскими изделиями (указывай родительское изделие вместо модуля):\n'
        + module_lines + '\n\n'
        'Строгие правила логики разметки:\n'
        '1. СМОТРИ НА КОНТЕКСТ, НЕ НА ОТДЕЛЬНЫЕ СЛОВА: ставь тип материала или изделие только если пост '
        'реально об этом (главная тема или существенная часть), а не из-за мимолётно брошенной фразы.\n'
        '2. Игнорируй отрицания (например, «не про Навигатор», «не все про Навигатор», «кроме Чуда») — '
        'не добавляй изделие, если автор пишет, что речь не о нём.\n'
        '3. Игнорируй разговорные, образные и общие слова (например, «типа чудо же!», «просто любовь», '
        '«чистое небо», «река жизни», «нить повествования»), если они не обозначают конкретное изделие.\n'
        '4. "Вебинары и эфиры": ставь этот тип для вебинаров, прямых эфиров, а также совместных видео/аудио '
        'записей, созвонов и бесед Михаила с кем-то (даже если слова «эфир» или «вебинар» нет в тексте, '
        'например: «потрепались с Сергеем», «запись вышла», «созвонились без плана»).\n'
        '5. "Практикум": ставь ТОЛЬКО если пост действительно посвящён Практикуму (отзыв на Практикум, '
        'стоимость/набор/условия Практикума, разбор занятий). НЕ ставь на мимолётные фразы вроде '
        '«подробнее с этим разбираемся на Практикуме» или «участникам Практикума понятно».\n'
        '6. "Ответы на вопросы": ставь ТОЛЬКО если автор реально ОТВЕЧАЕТ на вопросы читателей '
        '(«тут спросили… я ответил», «полетели вопросы», разбор вопросов). НЕ ставь, если автор просто '
        'предлагает их задавать («не стесняйтесь задавать вопросы»).\n'
        '7. "Инструкция": ставь, если автор объясняет, как что-то правильно делать (например, как правильно '
        'сфотографировать предмет на зарядку, как носить или применять изделие).\n'
        '8. "Трансляционная зарядка": ставь, если пост заметно посвящён зарядке физических предметов по фото, '
        'правилам, ценам или скидкам на зарядку. НЕ ставь на переносные выражения («заряд энергии», '
        '«утренняя зарядка») и мимолётные скобки («затрагивает и кулоны, и зарядку предметов»).\n'
        '9. ОБЩИЙ ПРАЙС ИЛИ АКЦИЯ НА ВЕСЬ КАТАЛОГ ("is_catalog_overview"): если это пост со списком цен '
        'или скидками на ВЕСЬ ассортимент (упоминается 8 и более разных изделий в виде перечня/прайса), '
        'верни "is_catalog_overview": true и НЕ вываливай все изделия в "products" (оставь "products": [] '
        'или укажи только 1–2 изделия, если о них есть отдельный акцент вне списка).\n'
        '10. КРИТИЧНОЕ РАЗЛИЧИЕ (не путай эти три формата, см. quantum-energy.ru/zaryadka и /translation):\n'
        '   • Трансляционная зарядка (/zaryadka) — программа переносится по фото на ЛИЧНЫЙ ФИЗИЧЕСКИЙ предмет человека '
        '(браслет, кольцо, цепочка, кулон, пояс) и остаётся на нём НАВСЕГДА. Это НЕ онлайн-трансляция!\n'
        '   • Физический кулон (/katalog) — готовое изделие Quantum Magic (25/40/50 мм), работает постоянно.\n'
        '   • Онлайн-трансляции (/translation) — ВИРТУАЛЬНЫЕ изделия без физического носителя: программы включаются '
        'дистанционно на человека/группу/помещение ПО ПОДПИСКЕ (по времени) в личном кабинете.\n'
        '   Поле "is_online_translation" ставь true ТОЛЬКО если пост реально посвящён подписке/работе с онлайн-трансляциями '
        'в личном кабинете. Если пост про зарядку предметов (даже если там вскользь сказано «тут путаница, для дома есть '
        'трансляции на помещение» или «изделия/трансляции/самоделки»), ОБЯЗАТЕЛЬНО ставь "is_online_translation": false!\n'
        '11. Если ни один тип материала не подходит явно, укажи ["Комментарии автора"].\n'
        '12. Поле "review_products" заполняй только если среди типов есть "Отзывы" — укажи только те изделия из '
        '"products", на которые в посте реально есть отзыв (иначе []).\n'
        '13. Поле "test_review_products" заполняй только если среди типов есть и "Отзывы", и "Тестирование" — '
        'укажи изделия из "review_products", отзывы на которые относятся к тестированию (иначе []).\n\n'
        'Верни JSON строго вида:\n'
        '{"types": [...], "products": [...], "review_products": [...], "test_review_products": [...], '
        '"is_catalog_overview": false, "is_online_translation": false}\n\n'
        'Текст поста:\n' + text
    )


def tag_gemini(text, index, prod_to_shop, api_key, model_name=None):
    if not model_name:
        model_name, err = resolve_gemini_model(api_key)
        if not model_name:
            raise RuntimeError(err or 'не удалось выбрать модель Gemini')
    type_labels = [t['label'] for t in index['types']]
    prod_labels = [p['label'] for p in index['products']]
    prompt = _build_gemini_prompt(text, type_labels, prod_labels)
    payload = {
        'contents': [{'parts': [{'text': prompt}]}],
        'generationConfig': {
            'temperature': 0.1,
            'responseMimeType': 'application/json',
            'responseSchema': {
                'type': 'OBJECT',
                'properties': {
                    'types': {'type': 'ARRAY', 'items': {'type': 'STRING'}},
                    'products': {'type': 'ARRAY', 'items': {'type': 'STRING'}},
                    'review_products': {'type': 'ARRAY', 'items': {'type': 'STRING'}},
                    'test_review_products': {'type': 'ARRAY', 'items': {'type': 'STRING'}},
                    'is_catalog_overview': {'type': 'BOOLEAN'},
                    'is_online_translation': {'type': 'BOOLEAN'},
                },
                'required': ['types', 'products', 'review_products', 'test_review_products',
                             'is_catalog_overview', 'is_online_translation'],
            },
        },
    }
    url = '%s/models/%s:generateContent' % (GEMINI_API_BASE, model_name)
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        headers={'Content-Type': 'application/json; charset=utf-8', 'x-goog-api-key': api_key},
        method='POST',
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = json.loads(resp.read().decode('utf-8'))
    parts = raw['candidates'][0]['content']['parts']
    txt = ''.join(pt.get('text', '') for pt in parts if not pt.get('thought')).strip()
    if txt.startswith('```'):
        txt = re.sub(r'^```(?:json)?\s*|\s*```$', '', txt, flags=re.S).strip()
    data = json.loads(txt)
    if not isinstance(data, dict):
        raise ValueError('ожидался JSON-объект от Gemini')

    def norm_prods(items):
        out = []
        for item in items or []:
            if not isinstance(item, str):
                continue
            name = MODULE_TO_PARENT.get(item.strip().lower(), item.strip())
            if name in prod_labels:
                idx = prod_labels.index(name)
                if idx not in out:
                    out.append(idx)
        return out

    ty = _dedupe(type_labels.index(t) for t in (data.get('types') or []) if isinstance(t, str) and t in type_labels)
    if not ty and 'Комментарии автора' in type_labels:
        ty = [type_labels.index('Комментарии автора')]
    cat_s = 1 if data.get('is_catalog_overview') else 0
    tr_s = 1 if data.get('is_online_translation') else 0
    p = norm_prods(data.get('products'))
    price_idx = type_labels.index('Цены и акции') if 'Цены и акции' in type_labels else -1
    if (cat_s or (price_idx in ty and len(p) >= 8)):
        cat_s = 1
        p = []
    rev_idx = type_labels.index('Отзывы') if 'Отзывы' in type_labels else -1
    tst_idx = type_labels.index('Тестирование') if 'Тестирование' in type_labels else -1
    r = norm_prods(data.get('review_products')) if (rev_idx in ty and not cat_s) else []
    for idx in r:
        if idx not in p:
            p.append(idx)
    if rev_idx in ty and tst_idx in ty and not cat_s:
        raw_tr = data.get('test_review_products')
        tr = norm_prods(raw_tr) if raw_tr is not None else list(r)
        for idx in tr:
            if idx not in r:
                r.append(idx)
            if idx not in p:
                p.append(idx)
    else:
        tr = []
    l = sorted({prod_to_shop[x] for x in p if x in prod_to_shop})
    flags = {'tr_s': tr_s, 'cat_s': cat_s}
    return ty, p, r, tr, l, flags


def tag_post(text, index, prod_pats, prod_to_shop, api_key=None):
    if api_key:
        try:
            model_name, err = resolve_gemini_model(api_key)
            if not model_name:
                raise RuntimeError(err or 'no model')
            res = tag_gemini(text, index, prod_to_shop, api_key, model_name=model_name)
            return res + ('gemini (%s)' % model_name,)
        except Exception as e:
            err = '%s: %s' % (type(e).__name__, str(e)[:120])
            print('Gemini tagger fallback:', err, file=sys.stderr)
            res = tag(text, index, prod_pats, prod_to_shop)
            return res + ('fallback (%s)' % err,)
    res = tag(text, index, prod_pats, prod_to_shop)
    return res + ('fallback (no GEMINI_API_KEY)',)


def product_shop_map(index):
    """Какому пункту справочника магазина соответствует изделие — по уже размеченным постам."""
    votes = {}
    for post in index['posts']:
        if len(post.get('p', [])) == 1 and len(post.get('l', [])) == 1:
            votes.setdefault(post['p'][0], {}).setdefault(post['l'][0], 0)
            votes[post['p'][0]][post['l'][0]] += 1
    return {p: max(v, key=v.get) for p, v in votes.items()}


SERVICE_HINTS = r'(будет позже|чуть позже|завтра (?:добавлю|выложу)|карта дня|смена цепоч|начинаем эфир|эфир через|вебинар (?:начн|через|сегодня|завтра))'


# ---------------------------------------------------------------- основная работа

def run(store, now=None):
    now = now or datetime.now(MSK)
    index = store.get('index.json')
    if not index:
        raise RuntimeError('нет index.json на полке')
    hide = set(store.get('hide.json') or [])
    posts = index['posts']
    known = {}
    for post in posts:
        for mid in post.get('m') or [post['i']]:
            known[mid] = post
    last_seen = max(index.get('last_seen', 0), max(known))

    msgs = fetch_since(last_seen)
    prod_pats = product_patterns(index['products'])
    prod_to_shop = product_shop_map(index)
    api_key = os.environ.get('GEMINI_API_KEY', '').strip()
    texts_cache = {}

    def texts_for(year):
        if year not in texts_cache:
            texts_cache[year] = store.get('texts/%s.json' % year) or {}
        return texts_cache[year]

    gemini_model, gemini_err = resolve_gemini_model(api_key) if api_key else (None, 'no GEMINI_API_KEY')
    report = {'run': now.isoformat(timespec='seconds'), 'last_seen_before': last_seen,
              'gemini_key': 'present' if api_key else 'missing',
              'gemini_model': gemini_model,
              'added': [], 'merged': [], 'skipped': [], 'check': []}
    if gemini_err and api_key:
        report['gemini_error'] = gemini_err
    new_posts, prev_msg = [], None
    owner = {}  # номер сообщения -> запись (для склейки)
    for msg in msgs:
        if msg['service'] or (not msg['text'] and msg['id'] > last_seen):
            if msg['id'] > last_seen:
                report['skipped'].append({'i': msg['id'], 'why': 'служебное сообщение' if msg['service'] else 'без текста (файл, фото или видео)'})
            continue
        if not msg['text']:
            continue
        if msg['id'] <= last_seen:
            prev_msg = msg
            continue
        target = None
        if prev_msg and is_continuation(prev_msg, msg):
            target = owner.get(prev_msg['id']) or known.get(prev_msg['id'])
        if target is not None:
            year = target['d'][:4]
            tx = texts_for(year)
            tx[str(target['i'])] = (tx.get(str(target['i']), '') + '\n\n' + msg['text']).strip()
            target['m'] = sorted(set((target.get('m') or [target['i']]) + [msg['id']]))
            body = split_title(tx[str(target['i'])])[1] if target.get('t') else tx[str(target['i'])]
            target['x'] = excerpt(body, EXCERPT_TITLED if target.get('t') else EXCERPT)
            owner[msg['id']] = target
            report['merged'].append({'i': msg['id'], 'into': target['i']})
        else:
            d = msg['time'].astimezone(MSK).strftime('%Y-%m-%d')
            title, body = split_title(msg['text'])
            ty, p, r, tr, l, tflags, tagger = tag_post(msg['text'], index, prod_pats, prod_to_shop, api_key=api_key)
            post = {'i': msg['id'], 'd': d, 't': title, 'x': excerpt(body, EXCERPT_TITLED if title else EXCERPT), 'ty': ty, 'p': p, 'r': r, 'tr': tr}
            if l:
                post['l'] = l
            if tflags.get('tr_s'):
                post['tr_s'] = 1
            if tflags.get('cat_s'):
                post['cat_s'] = 1
            texts_for(d[:4])[str(msg['id'])] = msg['text']
            new_posts.append(post)
            owner[msg['id']] = post
            flags = []
            if re.search(SERVICE_HINTS, msg['text'], re.I) or len(msg['text']) < 40:
                flags.append('возможно служебное — решите, оставить ли')
            if not p and not tflags.get('cat_s'):
                flags.append('изделие не определилось')
            report['added'].append({'i': msg['id'], 'd': d, 'tipy': [index['types'][k]['label'] for k in ty],
                                    'izdeliya': [index['products'][k]['label'] for k in p],
                                    'tagger': tagger,
                                    'nachalo': msg['text'][:120], 'flags': flags,
                                    'telegram': 'https://t.me/%s/%d' % (CHANNEL, msg['id'])})
            if flags:
                report['check'].append(msg['id'])
        prev_msg = msg

    # новые посты — в начало, сверху самые свежие; скрытые по hide.json — убрать
    posts[:0] = sorted(new_posts, key=lambda x: -x['i'])
    if hide:
        removed = [x['i'] for x in posts if x['i'] in hide]
        posts[:] = [x for x in posts if x['i'] not in hide]
        report['hidden_by_list'] = removed
    index['last_seen'] = max([last_seen] + [m['id'] for m in msgs])
    index['generated'] = now.strftime('%Y-%m-%d')
    recount(index)

    changed = bool(new_posts or report['merged'] or report.get('hidden_by_list'))
    if changed:
        for year, tx in texts_cache.items():
            store.put('texts/%s.json' % year, tx, max_age=3600)
        store.put('index.json', index, max_age=300)
        store.put('latest.json', make_latest(index), max_age=300)
    if changed or not store.get('feed_first.json'):
        store.put('feed_first.json', make_feed_first(index, texts_cache, store), max_age=300)
    old = store.get('report.json') or {}
    history = ([report] + old.get('history', []))[:30]
    store.put('report.json', {'last': report, 'history': history}, max_age=60)
    return report


def recount(index):
    for t in index['types']:
        t['n'] = 0
    for p in index['products']:
        p['n'] = 0
    years = set()
    for post in index['posts']:
        for k in post.get('ty', []):
            index['types'][k]['n'] += 1
        for k in post.get('p', []):
            index['products'][k]['n'] += 1
        years.add(post['d'][:4])
    index['years'] = sorted(years, reverse=True)


def make_latest(index):
    types = [t['label'] for t in index['types']]
    prods = [p['label'] for p in index['products']]
    out = []
    for post in index['posts'][:LATEST_N]:
        out.append({'i': post['i'], 'd': post['d'], 't': post['t'], 'x': post['x'],
                    'ty': [types[k] for k in post.get('ty', [])], 'p': [prods[k] for k in post.get('p', [])]})
    return {'channel': index.get('channel', 'https://t.me/%s' % CHANNEL), 'posts': out}


def make_feed_first(index, texts_cache, store, limit=10):
    first_posts = index['posts'][:limit]
    texts = {}
    for post in first_posts:
        y = post['d'][:4]
        if y not in texts_cache:
            texts_cache[y] = store.get('texts/%s.json' % y) or {}
        pid = str(post['i'])
        if pid in texts_cache[y]:
            texts[pid] = texts_cache[y][pid]
    out = {
        'channel': index.get('channel', 'https://t.me/%s' % CHANNEL),
        'types': index['types'],
        'products': index['products'],
        'years': index['years'],
        'total': len(index['posts']),
        'posts': first_posts,
        'texts': texts,
    }
    for k in ('shop', 'buy_base', 'sam_base'):
        if k in index:
            out[k] = index[k]
    return out


def handler(event, context):
    token = (getattr(context, 'token', None) or {}).get('access_token')
    store = Store(bucket=os.environ['BUCKET'], prefix=os.environ.get('PREFIX', 'undermind/'), token=token)
    report = run(store)
    return {'statusCode': 200, 'body': json.dumps({k: report[k] for k in ('added', 'merged', 'skipped', 'check')}, ensure_ascii=False)}


if __name__ == '__main__':
    print(json.dumps(run(Store(local_dir=sys.argv[1])), ensure_ascii=False, indent=1))
