"""Обновление таблицы «Наличие» из Excel-файла китайцев.

Артём присылает боту .xls/.xlsx → бот разбирает файл, по новым машинам тянет с сайта avtomirhrb.ru
комплектацию, двигатель, л.с. и фото → показывает сводку → после «Применить» записывает в Google-таблицу
через Apps Script (веб-приложение, привязанное к таблице).

Что меняется в таблице:
  • машины, которые уже есть: цена, пробег, состояние, тройной тест (фото и комплектацию не трогаем — они выверены);
  • новые машины: добавляются строкой целиком, фото по стандартной схеме съёмки дилера;
  • машин нет в новом файле: скрываются (Показывать = «нет»), строки не удаляются.
"""
import hashlib
import html as htmlmod
import io
import re

import httpx

APPS_URL = "https://script.google.com/macros/s/AKfycbxChw0brlhEpt29yY1_Hk5Vg9YWtziUarbqkE_lcVa8yebI3wqHSGlgXew9GtFq_FQ5/exec"
SITE_TIMEOUT = httpx.Timeout(25.0, connect=10.0)

MON = {'январ': 1, 'феврал': 2, 'март': 3, 'апрел': 4, 'май': 5, 'мая': 5, 'июн': 6, 'июл': 7, 'август': 8,
       'сентябр': 9, 'октябр': 10, 'ноябр': 11, 'декабр': 12}


# ---------------------------------------------------------------- Excel

def read_rows(data: bytes, filename: str) -> list[list]:
    if filename.lower().endswith(".xls"):
        import xlrd
        book = xlrd.open_workbook(file_contents=data)
        sh = book.sheet_by_index(0)
        return [sh.row_values(i) for i in range(sh.nrows)]
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    return [list(r) for r in wb.worksheets[0].iter_rows(values_only=True)]


def cell_str(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def brand_model(s: str) -> tuple[str, str]:
    s = s.strip().replace('А', 'A')
    for k, v in {'AUDI': 'Audi', 'ŠKODA': 'Škoda', 'SKODA': 'Škoda', 'BMW mini': 'MINI', 'Lixiang': 'Li Auto',
                 'Volkswagen T-ROC': 'Volkswagen T-Roc', 'Mercedes Benz': 'Mercedes-Benz'}.items():
        s = s.replace(k, v)
    if s.startswith('MINI'):
        return 'MINI', 'Countryman' if 'ountryman' in s or s == 'MINI' else s[5:]
    if s.startswith('Li Auto'):
        return 'Li Auto', s[8:]
    m = re.match(r'MG\s*(\d+)$', s)
    if m:
        return 'MG', m.group(1)
    for b in ('Mercedes-Benz', 'Li Auto', 'Land Rover', 'Great Wall'):
        if s.startswith(b + ' '):
            return b, s[len(b) + 1:]
    p = s.split(' ', 1)
    return p[0], (p[1] if len(p) > 1 else '')


class CatalogFormatError(ValueError):
    """Ошибка формата, которую можно показать отправителю файла."""


# Сопоставляем только известные названия. Цена в $ и просто «Цена»
# не могут заменять юани. Первая метка каждого поля используется в подсказке.
_HEADERS = {
    'url': ('Ссылка на сайт', 'Ссылка', 'Ссылка на автомобиль', 'Ссылка на авто',
            'Ссылка на лот', 'URL', 'Link', '链接', '车辆链接'),
    'car': ('Модель автомобиля', 'Модель авто', 'Модель', 'Марка и модель',
            'Марка модель', 'Car model', 'Model', '车型'),
    'lot': ('Номер', 'Номер лота', 'Лот', 'Номер автомобиля', 'Lot', 'Lot No', '编号'),
    'color': ('Цвет кузова', 'Цвет', 'Color', 'Colour', '颜色', '车身颜色'),
    'trim': ('Конфигурация', 'Комплектация', 'Версия', 'Trim', '配置'),
    'date': ('Год выпуска', 'Дата выпуска', 'Год производства', 'Год', 'Year', '出厂日期'),
    'km': ('Пробег', 'Пробег км', 'Пробег в км', 'Mileage', 'Mileage km', '里程', '行驶里程'),
    'cond': ('Состояние автомобиля', 'Состояние авто', 'Состояние', 'Condition', '车况'),
    'test': ('Триангуляция (тройной тест)', 'Тройной тест', 'Триангуляция', 'Тройная проверка'),
    'hp': ('Л.с.', 'Мощность л.с.', 'Мощность двигателя л.с.', 'HP', '马力'),
    'price': ('Цена RMB', 'Цена в RMB', 'Цена CNY', 'Цена в CNY', 'Цена в юанях',
              'Цена юань', 'Цена юани', 'Цена юаней', 'RMB', 'CNY', 'Price RMB', 'Price CNY',
              '人民币价格', '价格人民币'),
}


def _label(value) -> str:
    text = cell_str(value).casefold().replace('ё', 'е')
    return re.sub(r'[\W_]+', '', text.replace('№', 'номер'))


_FIELD = {_label(alias): key for key, names in _HEADERS.items() for alias in names}


def _header(rows: list[list]) -> tuple[int, dict[str, int]]:
    # Ищем строку с наибольшим числом знакомых полей, пропуская примечания.
    best = {}
    duplicates = set()
    index = 0
    for i, row in enumerate(rows):
        fields, repeated = {}, set()
        for col, value in enumerate(row):
            key = _FIELD.get(_label(value))
            if key is None:
                continue
            if key in fields:
                repeated.add(key)
            fields[key] = col
        if len(fields) > len(best):
            best, duplicates, index = fields, repeated, i
        if len(best) == len(_HEADERS):
            break
    if len(best) < 3:
        raise CatalogFormatError(
            'Не нашёл заголовки на первом листе. Проверьте, что в одной строке есть '
            '«Ссылка на сайт», «Модель автомобиля», «Номер», «Цена RMB» и остальные поля выгрузки.')
    missing = [names[0] for key, names in _HEADERS.items() if key not in best]
    if missing:
        raise CatalogFormatError('Не нашёл столбцы в строке ' + str(index + 1) + ' — ' + ', '.join(missing) + '.')
    if duplicates:
        labels = ', '.join(_HEADERS[k][0] for k in _HEADERS if k in duplicates)
        raise CatalogFormatError('Несколько столбцов для одного поля — ' + labels + '. Оставьте по одному.')
    return index, best


def _whole_number(value: str, field: str, line: int, minimum: int) -> int:
    # Не записываем ноль вместо нераспознанных цены или пробега.
    number = re.sub(r'\s+', '', value)
    if not re.fullmatch(r'[0-9]{1,12}(?:[.,]0+)?', number):
        raise CatalogFormatError(f'Строка {line}. Проверьте поле «{field}». Ожидается целое число.')
    result = int(re.split(r'[.,]', number)[0])
    if result < minimum:
        raise CatalogFormatError(f'Строка {line}. Проверьте поле «{field}».')
    return result


def parse_excel(data: bytes, filename: str) -> list[dict]:
    rows = read_rows(data, filename)
    header, columns = _header(rows)
    out = []
    for line, row in enumerate(rows[header + 1:], start=header + 2):
        values = {key: cell_str(row[i]) if i < len(row) else '' for key, i in columns.items()}
        url = values['url']
        # Как и раньше, без ссылки поставщика автомобиль в каталог не включаем.
        if 'avtomir' not in url.lower():
            continue
        if not values['lot'] or not values['car']:
            raise CatalogFormatError(f'Строка {line}. Проверьте номер лота и модель автомобиля.')
        brand, model = brand_model(values['car'])
        ds = values['date'].lower()
        y = re.search(r'20\d\d', ds)
        if not y:
            raise CatalogFormatError(f'Строка {line}. Не удалось распознать год выпуска.')
        mon = next((v for k, v in MON.items() if k in ds), 1)
        hp = re.search(r'\d+', values['hp'])
        price = _whole_number(values['price'], 'Цена RMB', line, 1)
        km = _whole_number(values['km'], 'Пробег', line, 0)
        out.append(dict(
            lot=values['lot'], url=url.replace('https://', 'http://'), brand=brand, model=model,
            trim=re.sub(r'\s+', ' ', values['trim']), color=values['color'].replace(' /', '/').replace('Чёрный', 'Черный'),
            made=f"{y.group()}-{mon:02d}-01", km=km, cond=values['cond'], test=values['test'],
            hp=int(hp.group()) if hp else '', price=price))
    return out


# ---------------------------------------------------------------- сайт

def parse_page(html: str) -> dict | None:
    t = re.search(r'<title>(.*?)</title>', html, re.S)
    title = re.sub(r'\s*-\s*(汽车|Cars)\s*-\s*$', '', htmlmod.unescape(t.group(1)).strip()) if t else ''
    if not title or title == '404':
        return None
    text = htmlmod.unescape(re.sub(r'<[^>]+>', ' ', html))
    m = re.search(r'【排\s*量】\s*([^【]+)', text)
    cn = m.group(1).strip() if m else ''
    e = re.search(r'(\d\.\d)\s*([LT])?', cn, re.I)
    eng = ''
    if e and '续航' not in cn:
        letter = (e.group(2) or '').upper() or ('T' if re.search(r'\d\.\dT|TURBO|\d{3}T\b', title.upper()) or 'ALL4' in cn else 'L')
        eng = e.group(1) + letter
    h = re.search(r'(\d+)\s*马力', cn)
    urls = re.findall(r'<img[^>]+src="(https?://heyuncar\.bebestweb\.com/[^"]+)"', html)
    photos = [re.sub(r'^https?://heyuncar\.bebestweb\.com/', '', u).replace('.jpg', '') for u in urls]
    return dict(title=title, cn=cn, eng=eng, hp=int(h.group(1)) if h else '', photos=photos)


async def fetch_page(client: httpx.AsyncClient, url: str) -> dict | None:
    r = await client.get(url, timeout=SITE_TIMEOUT, follow_redirects=True)
    r.encoding = 'utf-8'
    return parse_page(r.text)


# ---------------------------------------------------------------- обогащение новой машины

CC = {('1.0T', None): 988, ('1.2T', None): 1197, ('1.3T', None): 1332, ('1.4T', None): 1395, ('1.4L', None): 1368,
      ('1.5L', None): 1498, ('1.5T', None): 1497, ('1.6L', None): 1591, ('1.6T', None): 1591, ('1.8L', None): 1798,
      ('1.8T', None): 1798, ('2.0L', None): 1998, ('2.0T', None): 1998, ('2.5L', None): 2487,
      ('1.4T', 'Kia'): 1353, ('1.4T', 'Hyundai'): 1353, ('1.5L', 'Kia'): 1497, ('1.5L', 'Hyundai'): 1497,
      ('1.5L', 'Toyota'): 1496, ('1.5T', 'BMW'): 1499, ('1.5T', 'MINI'): 1499, ('1.4T', 'Geely'): 1398,
      ('1.5T', 'Mercedes-Benz'): 1497, ('2.0L', 'Lexus'): 1986, ('2.0L', 'Subaru'): 1995}


def gearbox(title: str, typ: str) -> str:
    t = ' ' + title.upper() + ' '
    if typ == 'Электро':
        return 'редуктор'
    if 'CVT' in t:
        return 'вариатор'
    if re.search(r'\b(DSG|DCT|WET DCT)\b', t):
        return 'робот'
    if re.search(r'\b(AT|AUTOMATIC|AUTO)\b', t):
        return 'автомат'
    return ''


def drive(title: str) -> str:
    t = title.upper()
    if re.search(r'4WD|AWD|XDRIVE|4MATIC|QUATTRO|四驱|ALL4', t):
        return 'полный'
    if re.search(r'2WD|FWD|两驱', t):
        return 'передний'
    return ''


def std_photos(photos: list[str]) -> list[str]:
    """Стандартная схема съёмки дилера: 1–6 кузов, 7 торпедо, 10 передние сиденья, 11 задние, 12 шильдик.
    Кузов по кругу: 2,1,3,6,4,5. Шильдик и всё после 11-го не берём."""
    if len(photos) >= 11:
        idx = [2, 1, 3, 6, 4, 5, 7, 10, 11]
    else:
        idx = list(range(1, min(len(photos), 10) + 1))
    return [photos[i - 1] for i in idx if i <= len(photos)]


def encode_photos(paths: list[str]) -> str:
    if not paths:
        return ''
    pre = paths[0].rsplit('/', 1)[0]
    if all(p.rsplit('/', 1)[0] == pre for p in paths):
        return pre + ':' + ','.join(p.rsplit('/', 1)[1] for p in paths)
    return ','.join(paths)


def enrich(row: dict, site: dict) -> dict:
    title = site['title']
    m = re.search(r'\b(20\d\d|2\d Model)\b', title)
    trim = title[m.start():] if m else row['trim']
    if row['model'].isdigit() and trim.startswith(row['model'] + ' '):      # «Peugeot 2008 2022 …»
        trim = trim[len(row['model']) + 1:]
    trim = re.sub(r'^(20\d\d)\s*(года)?,?\s*', r'\1 ', re.sub(r'\s+', ' ', trim)).strip()
    eng = site['eng']
    typ = 'ДВС'
    if not eng:
        typ = 'Гибрид' if row['brand'] == 'Li Auto' else 'Электро'
    elif re.search(r'hybrid|гибрид|DM-i|混动', title, re.I):
        typ = 'Гибрид'
    eng_txt = 'электро' if typ == 'Электро' else (eng + (' гибрид' if typ == 'Гибрид' else '') if eng else '')
    cc = CC.get((eng, row['brand'])) or CC.get((eng, None)) or ''
    out = dict(row, trim=trim, eng=eng_txt, type=typ, cc=cc if typ != 'Электро' else '',
               hp=site['hp'] or row['hp'], gb=gearbox(title, typ), drive=drive(title + ' ' + site.get('cn', '')),
               photos=encode_photos(std_photos(site['photos'])), full=True)
    return out


def sheet_key(bot_token: str) -> str:
    return hashlib.sha256((bot_token + ':direct-sheet').encode()).hexdigest()


def norm(lot) -> str:
    return re.sub(r'^0+(?=\d)', '', str(lot).strip().upper())
