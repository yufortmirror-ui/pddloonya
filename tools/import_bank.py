"""Install a local, licensed Russian ABM ticket pack. Does not download questions."""
from __future__ import annotations
import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import uuid
import warnings
from collections import Counter
from pathlib import Path, PurePosixPath
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
Image.MAX_IMAGE_PIXELS = 24_000_000


def fail(message):
    raise ValueError(message)


def string(obj, key, limit=12000):
    val = obj.get(key)
    if not isinstance(val, str) or not val.strip() or len(val) > limit:
        fail(f'Поле {key}: нужен непустой текст длиной до {limit}.')
    return val.strip()


def positive_num(v, kind):
    if type(v) is int:
        return v
    pat = {'ticket': r'Билет\s*№?\s*(\d+)', 'number': r'Вопрос\s*№?\s*(\d+)'}[kind]
    match = re.fullmatch(pat, str(v).strip(), re.I)
    if not match:
        fail(f'Неверный номер: {v!r}')
    return int(match.group(1))


def contained(base, value):
    if not isinstance(value, str) or not value or len(value) > 400:
        fail('Нужен непустой относительный путь к файлу.')
    rel = PurePosixPath(value)
    if rel.is_absolute() or '..' in rel.parts or '\\' in value or ':' in value or '\x00' in value:
        fail(f'Разрешены только пути внутри пакета: {value!r}')
    path = (base / rel).resolve(strict=True)
    if not path.is_relative_to(base) or not path.is_file():
        fail(f'Файл не найден внутри пакета: {value!r}')
    return path


def readjson(file, maximum=18_000_000):
    if file.stat().st_size > maximum:
        fail('Слишком большой JSON.')
    def unique(pairs):
        d = {}
        for k, v in pairs:
            if k in d:
                fail(f'Повтор JSON-ключа: {k}')
            d[k] = v
        return d
    return json.loads(file.read_text('utf-8-sig'), object_pairs_hook=unique)


def normalize(item, fmt):
    if not isinstance(item, dict):
        fail('Запись должна быть JSON-объектом.')
    if fmt == 'standard':
        t, n = item.get('ticket'), item.get('number')
        if type(t) is not int or type(n) is not int:
            fail('ticket и number должны быть целыми числами.')
        row = dict(item)
    else:
        t = positive_num(item.get('ticket_number'), 'ticket')
        n = positive_num(item.get('title'), 'number')
        answers = item.get('answers')
        if not isinstance(answers, list) or not all(isinstance(a, dict) and type(a.get('is_correct')) is bool for a in answers):
            fail('Нужны answers с булевым is_correct для каждого варианта.')
        valid = [i for i, a in enumerate(answers) if a['is_correct']]
        if len(valid) != 1:
            fail('Должен быть ровно один правильный ответ.')
        row = {'question': item.get('question'), 'options': [a.get('answer_text') for a in answers],
               'correct': valid[0], 'explanation': item.get('answer_tip'), 'topics': item.get('topic'),
               'image': item.get('image')}
        if row['image'] in ('images/no_image.jpg', 'images/no_image.png', './images/no_image.jpg', './images/no_image.png'):
            row['image'] = None
    if not (1 <= t <= 40 and 1 <= n <= 20):
        fail('ticket должен быть 1–40, number 1–20.')
    ident = f't{t:02}q{n:02}'
    if 'id' in row and row['id'] != ident:
        fail(f'Несоответствие id и номера: {ident}.')
    options, topics = row.get('options'), row.get('topics')
    if not isinstance(options,list) or not 2 <= len(options) <= 5 or not all(isinstance(o,str) and o.strip() and len(o)<=1800 for o in options):
        fail(f'{ident}: требуется 2–5 непустых вариантов.')
    opts = [o.strip() for o in options]
    if len(set(o.casefold() for o in opts)) != len(opts):
        fail(f'{ident}: совпадающие варианты.')
    ci = row.get('correct')
    if type(ci) is not int or not 0 <= ci < len(opts):
        fail(f'{ident}: correct должен быть индексом варианта, начиная с нуля.')
    if not isinstance(topics,list) or not topics or not all(isinstance(k,str) and k.strip() and len(k)<=160 for k in topics):
        fail(f'{ident}: нужны темы.')
    return {'id':ident,'ticket':t,'number':n,'question':string(row,'question',1800),
            'options':opts,'correct':ci,'topics':list(dict.fromkeys(k.strip() for k in topics)),
            'explanation':string(row,'explanation',3500),'image':row.get('image')}


def materialize(src:Path,dest:Path):
    if src.stat().st_size > 16_000_000:
        fail(f'Рисунок слишком большой: {src.name}')
    with warnings.catch_warnings():
        warnings.simplefilter('error', Image.DecompressionBombWarning)
        with Image.open(src) as im:
            ext = {'JPEG':'.jpg','PNG':'.png','WEBP':'.webp'}.get(im.format)
            if not ext or getattr(im,'is_animated',False):
                fail(f'Нужен статичный JPEG, PNG или WebP: {src.name}')
            if max(im.size) > 10000 or min(im.size)<1 or im.width * im.height > Image.MAX_IMAGE_PIXELS:
                fail(f'Неподходящие размеры: {src.name}')
            im.verify()
        with Image.open(src) as im:
            im.load()
    data = src.read_bytes()
    name = hashlib.sha256(data).hexdigest()+ext
    if not (dest/name).exists():
        (dest/name).write_bytes(data)
    return name


def install(package:Path, output:Path, check=False):
    base = package.resolve(strict=True)
    manifest = readjson(contained(base,'manifest.json'),100_000)
    if not isinstance(manifest,dict) or manifest.get('schema') != 1 or manifest.get('category') != 'ABM':
        fail('В manifest.json обязательны schema: 1 и category: "ABM".')
    fmt = manifest.get('format', 'standard')
    if fmt not in ('standard','tickets'):
        fail('Поддерживаются форматы standard и tickets.')
    source = string(manifest,'source',1400)
    edition = string(manifest,'edition',250)
    rights = string(manifest,'rights',1500)
    licensefile = contained(base,string(manifest,'rights_file',400))
    if licensefile.stat().st_size > 150000 or not licensefile.read_text('utf-8-sig').strip():
        fail('rights_file должен содержать текст условий/основания использования.')
    files = manifest.get('files')
    if not isinstance(files,list) or not 1<=len(files)<=40:
        fail('Нужен массив files из 1–40 локальных JSON с вопросами.')
    rows = []
    for file in files:
        batch = readjson(contained(base,file))
        if not isinstance(batch,list) or len(batch)>800:
            fail('Каждый JSON должен содержать массив из не более чем 800 вопросов.')
        for item in batch:
            rows.append(normalize(item,fmt))
    expected = {f't{t:02}q{n:02}' for t in range(1,41) for n in range(1,21)}
    if len(rows) != 800 or {r['id'] for r in rows} != expected:
        fail('Нужны все 40×20 различных пар билет/вопрос (ровно 800, без дублей).')
    if not any(r['image'] is not None for r in rows):
        fail('Полный комплект АВМ содержит задания со схемами: проверьте, что изображения не пропущены.')
    output = output.resolve()
    # Immutable version directories keep the previous active bank usable on validation failure.
    targetdir = None if check else output.parent
    if targetdir:
        targetdir.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=targetdir) as tmp:
        stage = Path(tmp)
        bank = stage/'bank'; bank.mkdir()
        images = bank/'images'; images.mkdir()
        filemap = {}
        marker = uuid.uuid4().hex
        for row in rows:
            ref = row['image']
            if ref is not None:
                p = contained(base,ref)
                if p not in filemap:
                    filemap[p] = materialize(p,images)
                row['image'] = f'pdd_content/banks/{marker}/images/{filemap[p]}'
            row['source'] = source
        rows.sort(key=lambda r:(r['ticket'],r['number']))
        (bank/'RIGHTS.txt').write_text(licensefile.read_text('utf-8-sig'),'utf8')
        metadata={'category':'ABM','edition':edition,'source':source,'rights':rights,
                  'imported_utc':dt.datetime.now(dt.timezone.utc).isoformat(),'questions':800,
                  'image_questions':sum(r['image'] is not None for r in rows),
                  'distinct_images':len(list(images.iterdir())), 'topics':dict(Counter(t for r in rows for t in r['topics']))}
        (bank/'metadata.json').write_text(json.dumps(metadata,ensure_ascii=False,indent=2),'utf8')
        normalized = stage/'questions.json'
        normalized.write_text(json.dumps(rows,ensure_ascii=False,indent=2)+'\n','utf8')
        if not check:
            output.mkdir(parents=True,exist_ok=True)
            bankdir = output/'banks'; bankdir.mkdir(exist_ok=True)
            if output.name != 'pdd_content':
                fail('Каталог назначения должен называться pdd_content.')
            os.replace(bank,bankdir/marker)
            # Update active questions only after all assets and provenance have been committed.
            os.replace(normalized,output/'questions.json')
        return metadata


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('package',type=Path,help='каталог с manifest.json и разрешёнными материалами')
    parser.add_argument('--check',action='store_true',help='только провести полную проверку')
    parser.add_argument('--out',type=Path,default=ROOT/'pdd_content')
    args=parser.parse_args()
    try:
        m=install(args.package,args.out,args.check)
    except (ValueError,OSError,Image.DecompressionBombError,Image.DecompressionBombWarning) as e:
        print(f'Импорт отменён: {e}',file=sys.stderr)
        return 2
    print(f"{'Проверено' if args.check else 'Установлено'}: 40 билетов × 20 вопросов. "
          f"С иллюстрациями: {m['image_questions']}; различных файлов: {m['distinct_images']}. "
          f"Редакция по сведениям поставщика: {m['edition']}.")
    return 0

if __name__=='__main__':
    raise SystemExit(main())
