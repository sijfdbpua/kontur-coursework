#!/usr/bin/env python3
"""Сборка пояснительной записки из одного источника — content.md.

    python build_report.py            # проверка текста, main.tex и Курсовой_проект.docx
    python build_report.py --pdf      # то же + main.pdf (XeLaTeX) и PDF из Word-версии

Для Word-версии нужен пакет python-docx. Оглавление в ней заполняет LibreOffice
(через Python-UNO); без LibreOffice файл .docx всё равно создаётся, а оглавление
обновляется в Word командой «Обновить поле».

Разметка content.md: «# » — глава или структурный раздел, «## » — подраздел,
абзацы, списки «- » и «1. », ссылки на источники [n] и две строки-маркера:
[ТАБЛИЦА: подпись | доли ширины столбцов] перед таблицей Markdown и
[РИСУНОК: файл[; файл…] | подпись | доля ширины].
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = HERE / 'content.md'
TEX = HERE / 'main.tex'
DOCX = HERE / 'Курсовой_проект.docx'
DOCX_PDF = HERE / 'Курсовой_проект.pdf'

TITLE = {
    'topic': 'Разработка клиент-серверного приложения для управления заявками '
             'на обслуживание оборудования в АПК',
    'discipline': 'Разработка профессиональных приложений',
    'course': '2',
    'group': 'ДЭ 21-25',
    'student': 'Павленко Богдан Евгеньевич',
    'cityyear': 'Москва 2026',
    'direction': '09.03.02 Информационные системы и технологии',
    'profile': 'Большие данные и машинное обучение',
    # Руководитель по странице преподавателя на сайте университета. Пустая строка оставит линию пустой.
    'supervisor': 'канд.\u00a0физ.-мат.\u00a0наук, доцент Калитвин\u00a0В.\u00a0А.',
}
# Элементы w:pPr, которые по схеме OOXML идут после w:pBdr: граница абзаца вставляется перед ними.
PPR_AFTER_BORDER = ('w:shd', 'w:tabs', 'w:suppressAutoHyphens', 'w:kinsoku', 'w:wordWrap', 'w:overflowPunct',
                    'w:topLinePunct', 'w:autoSpaceDE', 'w:autoSpaceDN', 'w:bidi', 'w:adjustRightInd',
                    'w:snapToGrid', 'w:spacing', 'w:ind', 'w:contextualSpacing', 'w:mirrorIndents',
                    'w:suppressOverlap', 'w:jc', 'w:textDirection', 'w:textAlignment', 'w:textboxTightWrap',
                    'w:outlineLvl', 'w:divId', 'w:cnfStyle', 'w:rPr', 'w:sectPr', 'w:pPrChange')
SPECIAL = {'Введение': 'intro', 'Заключение': 'conclusion',
           'Список использованных источников': 'bib', 'Приложения': 'appendix'}
PANEL = 'абвгде'


class ContentError(Exception):
    pass


# --------------------------------------------------------------------------- разбор

def parse(text):
    """Превращает content.md в список блоков (kind, ...)."""
    lines = text.splitlines()
    blocks, i = [], 0

    def is_item(s, ordered):
        return bool(re.match(r'\d+\.\s', s)) if ordered else s.startswith('- ')

    while i < len(lines):
        line = lines[i].rstrip()
        if not line.strip():
            i += 1
            continue
        if line.startswith('## '):
            blocks.append(('h2', line[3:].strip()))
            i += 1
            continue
        if line.startswith('# '):
            blocks.append(('h1', line[2:].strip()))
            i += 1
            continue
        m = re.fullmatch(r'\[ТАБЛИЦА:\s*(.+?)\s*\|\s*([\d.,\s]+)\]', line)
        if m:
            caption, widths = m.group(1), [float(w) for w in m.group(2).split(',')]
            i += 1
            while i < len(lines) and not lines[i].strip():
                i += 1
            rows = []
            while i < len(lines) and lines[i].lstrip().startswith('|'):
                cells = [c.strip() for c in lines[i].strip().strip('|').split('|')]
                if not all(re.fullmatch(r':?-{3,}:?', c) for c in cells):
                    rows.append(cells)
                i += 1
            if len(rows) < 2:
                raise ContentError(f'Таблица «{caption}»: нет строк после маркера')
            header, body = rows[0], rows[1:]
            bad = [r for r in body if len(r) != len(header)]
            if bad or len(widths) != len(header):
                raise ContentError(f'Таблица «{caption}»: число столбцов не совпадает')
            blocks.append(('table', caption, widths, header, body))
            continue
        m = re.fullmatch(r'\[РИСУНОК:\s*(.+?)\s*\|\s*(.+?)\s*(?:\|\s*([\d.]+)\s*)?\]', line)
        if m:
            files = [f.strip() for f in m.group(1).split(';')]
            blocks.append(('figure', files, m.group(2), float(m.group(3)) if m.group(3) else None))
            i += 1
            continue
        for kind, ordered in (('ol', True), ('ul', False)):
            if is_item(line, ordered):
                items = []
                while i < len(lines) and is_item(lines[i], ordered):
                    items.append(re.sub(r'^(\d+\.|-)\s+', '', lines[i]).strip())
                    i += 1
                blocks.append((kind, items))
                break
        else:
            para = [line.strip()]
            i += 1
            while (i < len(lines) and lines[i].strip() and not lines[i].startswith(('#', '[', '|', '- '))
                   and not re.match(r'\d+\.\s', lines[i])):
                para.append(lines[i].strip())
                i += 1
            blocks.append(('p', ' '.join(para)))
    return blocks


REF_RE = re.compile(r'(таблиц|рисун)\w*\s+((?:\d+\.\d+)(?:\s*(?:,|и|–|-)\s*\d+\.\d+)*)', re.I)


def object_refs(text):
    """Ссылки на таблицы и рисунки в тексте: пары (вид, номер), диапазоны «3.1–3.4» раскрываются."""
    for word, nums in REF_RE.findall(text):
        kind = 'table' if word.lower().startswith('табл') else 'figure'
        found = re.findall(r'\d+\.\d+', nums)
        for a, b1, c, d1 in re.findall(r'(\d+)\.(\d+)\s*[–-]\s*(\d+)\.(\d+)', nums):
            if a == c:
                found += [f'{a}.{k}' for k in range(int(b1) + 1, int(d1))]
        yield from ((kind, n) for n in found)


def block_text(b):
    """Текст блока, в котором могут встретиться ссылки на объекты."""
    if b[0] == 'p':
        return b[1]
    if b[0] in ('ul', 'ol'):
        return '\n'.join(b[1])
    if b[0] == 'table':
        return '\n'.join(c for row in [b[4]] + b[5] for c in row)
    return ''


def structure(blocks):
    """Нумерует главы, таблицы и рисунки, проверяет ссылки. Возвращает (документ, источники)."""
    doc, sources, errors, warnings = [], [], [], []
    part, chapter, section, counters = None, 0, 0, {}
    for block in blocks:
        kind = block[0]
        if kind == 'h1':
            title = block[1]
            m = re.fullmatch(r'Глава (\d+)\. (.+)', title)
            if m:
                chapter += 1
                section = 0
                if int(m.group(1)) != chapter:
                    errors.append(f'Глава «{title}»: ожидался номер {chapter}')
                part = 'chapter'
                counters[chapter] = {'table': 0, 'figure': 0}
                doc.append(('chapter', chapter, m.group(2)))
            elif title in SPECIAL:
                part = SPECIAL[title]
                doc.append((part, title))
            else:
                errors.append(f'Неизвестный заголовок первого уровня: «{title}»')
            continue
        if kind == 'h2':
            title = block[1]
            if part == 'chapter':
                section += 1
                m = re.fullmatch(r'(\d+)\.(\d+)\. (.+)', title)
                if not m or (int(m.group(1)), int(m.group(2))) != (chapter, section):
                    errors.append(f'Подраздел «{title}»: ожидался номер {chapter}.{section}')
                    doc.append(('section', f'{chapter}.{section}', title))
                else:
                    doc.append(('section', f'{chapter}.{section}', m.group(3)))
            elif part == 'appendix':
                if not re.fullmatch(r'Приложение [А-Я]\. .+', title):
                    errors.append(f'Заголовок приложения «{title}» должен иметь вид «Приложение А. …»')
                doc.append(('appendix_section', title))
            else:
                errors.append(f'Подраздел «{title}» вне главы')
            continue
        if part == 'bib':
            if kind != 'ol':
                errors.append('В списке источников допускается только нумерованный список')
            else:
                sources.extend(block[1])
            continue
        if kind in ('table', 'figure'):
            if part != 'chapter':
                errors.append(f'{kind}: «{block[2] if kind == "figure" else block[1]}» вне главы')
                continue
            counters[chapter][kind] += 1
            number = f'{chapter}.{counters[chapter][kind]}'
            doc.append((kind, number) + block[1:])
            if kind == 'figure':
                for f in block[1]:
                    if not (HERE / f).is_file():
                        errors.append(f'Рисунок {number}: нет файла {f}')
            continue
        doc.append(block)

    # Ссылки на таблицы и рисунки.
    defined = {('table', b[1]) for b in doc if b[0] == 'table'} | {('figure', b[1]) for b in doc if b[0] == 'figure'}
    text_parts = []
    for b in doc:
        if b[0] == 'p':
            text_parts.append(b[1])
        elif b[0] in ('ul', 'ol'):
            text_parts.extend(b[1])
        elif b[0] == 'table':
            text_parts.extend(c for row in [b[4]] + b[5] for c in row)
    text = '\n'.join(text_parts)
    referenced = set()
    for kind, n in object_refs(text):
        referenced.add((kind, n))
        if (kind, n) not in defined:
            errors.append(f'Ссылка на несуществующий объект: {"таблица" if kind == "table" else "рисунок"} {n}')
    for kind, n in sorted(defined - referenced):
        warnings.append(f'{"Таблица" if kind == "table" else "Рисунок"} {n} не упоминается в тексте')

    # Источники: каждый процитирован, нумерация — по первому упоминанию.
    cited = [int(n) for n in re.findall(r'\[(\d+)\]', text)]
    first = list(dict.fromkeys(cited))
    if sorted(first) != list(range(1, len(sources) + 1)):
        missing = sorted(set(range(1, len(sources) + 1)) - set(first))
        extra = sorted(set(first) - set(range(1, len(sources) + 1)))
        errors.append(f'Источники: не процитированы {missing}, нет в списке {extra}')
    elif first != sorted(first):
        errors.append(f'Источники пронумерованы не в порядке первого упоминания: {first}')
    return doc, sources, errors, warnings


# --------------------------------------------------------------------------- типографика

def nbsp(s):
    """Неразрывные пробелы: перед тире, после «№», в сокращениях, инициалах, числах и ссылках."""
    s = s.replace(' — ', '\u00a0— ')
    s = re.sub(r'№ (?=\S)', '№\u00a0', s)
    s = re.sub(r'\bт\. (?=[едп]\.)', 'т.\u00a0', s)
    s = re.sub(r'(?<=\b[А-ЯЁ]\.) (?=[А-ЯЁ]\.)', '\u00a0', s)
    s = re.sub(r'(?<=\d) (?=\d{3}\b)', '\u00a0', s)
    s = re.sub(r'(?<=\d) (?=(?:с|мс|мин|ч|мм|см|МБ|КБ|ГБ|%|pt)(?![\w-]))', '\u00a0', s)
    # «таблице 2.3», «рисунок 3.4», «приложение А»: номер не остаётся один в начале строки.
    s = re.sub(r'(?<![А-Яа-яЁё])((?:[Тт]абл|[Рр]ис|[Гг]лав|[Рр]аздел|[Пп]одраздел|[Пп]риложени)[а-яё]*\.?) '
               r'(?=\d|[А-ЯЁ](?![а-яё]))', '\\1\u00a0', s)
    # Ссылка на источник [n] не переносится отдельно от текста, к которому относится.
    s = re.sub(r' (?=\[\d+\])', '\u00a0', s)
    return s


# --------------------------------------------------------------------------- LaTeX

TEX_ESCAPES = {'\\': r'\textbackslash{}', '&': r'\&', '%': r'\%', '$': r'\$', '#': r'\#', '_': r'\_',
               '{': r'\{', '}': r'\}', '~': r'\textasciitilde{}', '^': r'\textasciicircum{}'}


def tex_text(s):
    s = re.sub(r'[\\&%$#_{}~^]', lambda m: TEX_ESCAPES[m.group(0)], nbsp(s))
    s = re.sub(r'\s*\[(\d+)\]', r'~\\cite{src\1}', s)
    s = re.sub(r'(?<=\S)/(?=\S)', r'/\\allowbreak{}', s).replace(r'\_', r'\_\allowbreak{}')
    return s.replace('\u00a0', '~')


def tex_source(entry):
    parts = re.split(r'(https?://\S+?)(?=\s|$)', entry)
    out = []
    for k, part in enumerate(parts):
        if k % 2:
            out.append(r'\url{' + part + '}')
        else:
            out.append(re.sub(r'[\\&%$#_{}~^]', lambda m: TEX_ESCAPES[m.group(0)], nbsp(part)).replace('\u00a0', '~'))
    return ''.join(out)


SHORT_TABLE = 8  # короткая таблица (не больше стольких строк) не разрывается между страницами


def tex_table(number, caption, widths, header, body):
    n, total = len(widths), sum(widths)
    pad = 2 * 4 + (n + 1) / n * 0.4  # \tabcolsep = 4pt, \arrayrulewidth = 0.4pt
    cols = '|'.join(r'>{\raggedright\arraybackslash\hspace{0pt}}p{\dimexpr%.4f\linewidth-%.2fpt\relax}' % (w / total, pad)
                    for w in widths)
    head = ' & '.join(r'\textbf{' + tex_text(h) + '}' for h in header) + r' \\ \hline'
    n_rows = len(body)
    caption_line = r'\caption{' + tex_text(caption) + r'}\label{tab:' + number + '}'
    if n_rows <= SHORT_TABLE:
        # Короткая таблица — плавающий объект: встаёт сразу после абзаца со ссылкой,
        # а если не помещается, уходит наверх следующей страницы целиком, и пустое
        # место заполняет текст (ГОСТ 7.32: после ссылки или на следующей странице).
        rows = [' & '.join(tex_text(c) for c in row) + r' \\ \hline' for row in body]
        return '\n'.join([
            r'\begin{table}[!htbp]',
            r'\small\singlespacing\centering',
            caption_line,
            r'\begin{tabular}{|' + cols + '|}',
            r'\hline ' + head,
            *rows,
            r'\end{tabular}',
            r'\end{table}',
        ])
    # Длинная таблица переносится с «Продолжением». Первая строка держится за
    # заголовком, последняя — за предпоследней. В longtable страница может
    # оборваться только внутри \hline (штраф между двумя копиями линии), поэтому
    # \\* сам по себе разрыв не запрещает: это делает \nbhline из преамбулы.
    tight = {0, n_rows - 2, n_rows - 1}
    rows = [' & '.join(tex_text(c) for c in row) + (r' \\* \nbhline' if k in tight else r' \\ \hline')
            for k, row in enumerate(body)]
    return '\n'.join([
        r'\begingroup\small\singlespacing',
        r'\begin{longtable}{|' + cols + '|}',
        caption_line + r'\\',
        r'\hline ' + head,
        r'\endfirsthead',
        r'\multicolumn{%d}{@{}l}{\normalsize Продолжение таблицы~\thetable}\\' % n,
        r'\hline ' + head,
        r'\endhead',
        *rows,
        r'\end{longtable}',
        r'\endgroup',
    ])


def tex_figure(number, files, caption, width):
    lines = [r'\begin{figure}[!htbp]', r'\centering']
    if len(files) == 1:
        if width:
            lines.append(r'\includegraphics[width=%.2f\textwidth]{%s}' % (width, files[0]))
        else:
            lines.append(r'\includegraphics[width=\textwidth,height=0.6\textheight,keepaspectratio]{%s}' % files[0])
    else:
        share = 0.95 / len(files)
        panels = [r'\begin{minipage}[t]{%.3f\textwidth}\centering\includegraphics[width=\linewidth]{%s}\\[3pt]%s)'
                  r'\end{minipage}' % (share, f, PANEL[k]) for k, f in enumerate(files)]
        lines.append('\\hfill\n'.join(panels))
    lines += [r'\caption{' + tex_text(caption) + r'}\label{fig:' + number + '}', r'\end{figure}']
    return '\n'.join(lines)


def build_tex(doc, sources):
    t = TITLE
    out = [
        '% !TEX program = xelatex',
        '% Файл создан build_report.py из content.md. Текст правится в content.md, затем: python build_report.py',
        '% Оформление — класс timcw.cls Калитвина В. А.',
        r'\documentclass{timcw}',
        r'\usepackage{longtable,array}',
        r'\usepackage[section]{placeins}',
        r'\usepackage{enumitem}',
        r'\usepackage{caption}',
        r'\usepackage{xurl}',
        r'\usepackage[hidelinks,unicode]{hyperref}',
        r'\DeclareCaptionLabelSeparator{emdash}{~— }',
        r'\captionsetup{labelsep=emdash,font=normalsize,skip=6pt}',
        r'\captionsetup[table]{name=Таблица,justification=raggedright,singlelinecheck=false,position=top}',
        r'\captionsetup[figure]{name=Рисунок,justification=centering}',
        r'\urlstyle{same}',
        r'\renewcommand{\floatpagefraction}{0.8}',
        r'\renewcommand{\topfraction}{0.85}',
        r'\renewcommand{\textfraction}{0.1}',
        r'\makeatletter',
        r'% \hline без точки разрыва: на время линии штраф longtable становится запретом',
        r'\newcommand{\nbhline}{\noalign{\global\@lowpenalty=-\@M\relax}\hline'
        r'\noalign{\global\@lowpenalty=51\relax}}',
        r'\makeatother',
        r'\setlist{nosep,wide=\parindent}',
        r'\setlist[itemize]{label=--}',
        r'\setlist[enumerate]{label=\arabic*.}',
        r'\setlength{\emergencystretch}{3em}',
        r'\titlespacing*{\chapter}{0pt}{0pt}{1.1\baselineskip}',
        r'\setlength{\parindent}{1.25cm}',
        r'\setlength{\tabcolsep}{4pt}',
        r'\renewcommand{\arraystretch}{1.18}',
        r'\cwtopic{%s}' % t['topic'],
        r'\cwcourse{%s}' % t['course'],
        r'\cwgroup{%s}' % t['group'],
        r'\cwstudent{%s}' % t['student'],
        r'\cwcityyear{%s}' % t['cityyear'],
        r'\cwdirection{%s}' % t['direction'],
        r'\cwprofile{%s}' % t['profile'],
        r'\cwsupervisor{%s}' % t['supervisor'].replace('\u00a0', '~'),
        r'\begin{document}',
        r'\cwtitle',
        r'{\singlespacing\setlength{\cftbeforetoctitleskip}{0pt}\tableofcontents\par}',
        r'\clearpage',
    ]
    for b in doc:
        kind = b[0]
        if kind == 'intro':
            out.append('\n\\intro\n')
        elif kind == 'conclusion':
            out.append('\n\\conclusion\n')
        elif kind == 'chapter':
            out.append('\n\\chapter{%s}\n' % tex_text(b[2]))
        elif kind == 'section':
            out.append('\n\\section{%s}\n' % tex_text(b[2]))
        elif kind == 'bib':
            out.append('\n\\clearpage\\centeredrefname\n\\phantomsection'
                       '\\addcontentsline{toc}{chapter}{Список использованных источников}\n'
                       '\\begin{thebibliography}{99}')
            out += [r'\bibitem{src%d} %s' % (k, tex_source(s)) for k, s in enumerate(sources, 1)]
            out.append('\\end{thebibliography}')
        elif kind == 'appendix':
            out.append('\n\\clearpage\\applications\n')
        elif kind == 'appendix_section':
            title = tex_text(b[1])
            out.append('\n\\section*{%s}\n\\addcontentsline{toc}{section}{%s}\n' % (title, title))
        elif kind == 'p':
            out.append(tex_text(b[1]) + '\n')
        elif kind in ('ul', 'ol'):
            env = 'itemize' if kind == 'ul' else 'enumerate'
            out.append('\\begin{%s}\n%s\n\\end{%s}\n' % (env, '\n'.join(r'\item ' + tex_text(x) for x in b[1]), env))
        elif kind == 'table':
            out.append(tex_table(*b[1:]) + '\n')
        elif kind == 'figure':
            out.append(tex_figure(*b[1:]) + '\n')
    out.append(r'\end{document}')
    return '\n'.join(out) + '\n'


def run_xelatex():
    for attempt in (1, 2, 3):
        result = subprocess.run(['xelatex', '-interaction=nonstopmode', '-halt-on-error', TEX.name],
                                cwd=HERE, capture_output=True, text=True)
        if result.returncode:
            sys.exit('XeLaTeX завершился с ошибкой:\n' + result.stdout[-3000:])
    log = (HERE / 'main.log').read_text(errors='replace')
    issues = re.findall(r'^(Overfull \\hbox.*|LaTeX Warning: .*)$', log, re.M)
    for name in ('aux', 'log', 'out', 'toc'):
        (HERE / f'main.{name}').unlink(missing_ok=True)
    return issues


# --------------------------------------------------------------------------- Word

def build_docx(doc, sources, path, plan=None, marks=False):
    """Пишет Word-версию и возвращает порядок, в котором выведены блоки content.md.

    plan — правки вёрстки по замерам LibreOffice: {'after': {объект: блок}} ставит
    рисунок или короткую таблицу сразу после указанного абзаца, {'split': {таблица:
    [строки]}} начинает с этих строк «Продолжение таблицы» на новой странице.
    marks=True расставляет скрытые закладки _kb…/_kr…, по которым LibreOffice
    измеряет положение блоков и строк таблиц (перед сохранением он их удаляет).
    """
    from docx import Document
    from docx.enum.table import WD_TABLE_ALIGNMENT, WD_CELL_VERTICAL_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK, WD_LINE_SPACING
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Cm, Mm, Pt, RGBColor
    from docx.image.image import Image

    TEXT_WIDTH = 17.0  # см: 210 − 30 − 10 мм
    # В документе задан Times New Roman: так его увидит Word у проверяющего. LibreOffice без этого
    # шрифта подставляет метрически совместимый Liberation Serif, поэтому замеры вёрстки не меняются.
    FONT = 'Times New Roman'
    d = Document()

    def set_fonts(rpr_owner, name=FONT):
        rpr = rpr_owner.get_or_add_rPr()
        fonts = rpr.find(qn('w:rFonts'))
        if fonts is None:
            fonts = OxmlElement('w:rFonts')
            rpr.insert(0, fonts)
        for attr in ('ascii', 'hAnsi', 'eastAsia', 'cs'):
            fonts.set(qn('w:' + attr), name)
        for attr in ('asciiTheme', 'hAnsiTheme', 'eastAsiaTheme', 'cstheme'):
            fonts.attrib.pop(qn('w:' + attr), None)

    def set_lang(rpr_owner):
        rpr = rpr_owner.get_or_add_rPr()
        lang = rpr.find(qn('w:lang'))
        if lang is None:
            lang = OxmlElement('w:lang')
            rpr.append(lang)
        lang.set(qn('w:val'), 'ru-RU')
        lang.set(qn('w:eastAsia'), 'ru-RU')

    # Значения по умолчанию и стили.
    defaults = d.styles.element.find(qn('w:docDefaults'))
    rpr_default = defaults.find(qn('w:rPrDefault')).find(qn('w:rPr'))
    fonts = rpr_default.find(qn('w:rFonts'))
    for attr in ('ascii', 'hAnsi', 'eastAsia', 'cs'):
        fonts.set(qn('w:' + attr), FONT)
    for attr in ('asciiTheme', 'hAnsiTheme', 'eastAsiaTheme', 'cstheme'):
        fonts.attrib.pop(qn('w:' + attr), None)
    lang = rpr_default.find(qn('w:lang'))
    if lang is None:
        lang = OxmlElement('w:lang')
        rpr_default.append(lang)
    lang.set(qn('w:val'), 'ru-RU')
    lang.set(qn('w:eastAsia'), 'ru-RU')

    styles = d.styles
    normal = styles['Normal']
    normal.font.size = Pt(14)
    set_fonts(normal.element)
    set_lang(normal.element)
    pf = normal.paragraph_format
    pf.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    pf.first_line_indent = Cm(1.25)
    pf.line_spacing_rule = WD_LINE_SPACING.ONE_POINT_FIVE
    pf.space_before = pf.space_after = Pt(0)
    pf.widow_control = True

    def heading(name, size, before, after, page_break):
        st = styles[name]
        st.font.size = Pt(size)
        st.font.bold = True
        st.font.italic = False
        st.font.color.rgb = RGBColor(0, 0, 0)
        color = st.element.rPr.find(qn('w:color'))
        for attr in ('themeColor', 'themeShade', 'themeTint'):
            color.attrib.pop(qn('w:' + attr), None)
        set_fonts(st.element)
        f = st.paragraph_format
        f.alignment = WD_ALIGN_PARAGRAPH.CENTER
        f.first_line_indent = Cm(0)
        f.left_indent = Cm(0)
        f.space_before, f.space_after = Pt(before), Pt(after)
        f.line_spacing_rule = WD_LINE_SPACING.ONE_POINT_FIVE
        f.keep_with_next = True
        f.page_break_before = page_break

    heading('Heading 1', 16, 0, 12, True)
    heading('Heading 2', 14, 12, 6, False)

    def para_style(name, base='Normal', size=None, align=None, indent=None, spacing=None, before=None,
                   after=None, keep=None, bold=None, left=None):
        try:
            st = styles[name]
        except KeyError:
            st = styles.add_style(name, 1)
        st.base_style = styles[base]
        st.quick_style = True
        if size:
            st.font.size = Pt(size)
        if bold is not None:
            st.font.bold = bold
        f = st.paragraph_format
        if align is not None:
            f.alignment = align
        if indent is not None:
            f.first_line_indent = Cm(indent)
        if left is not None:
            f.left_indent = Cm(left)
        if spacing is not None:
            f.line_spacing_rule = spacing
        if before is not None:
            f.space_before = Pt(before)
        if after is not None:
            f.space_after = Pt(after)
        if keep is not None:
            f.keep_with_next = keep
        return st

    SINGLE = WD_LINE_SPACING.SINGLE
    para_style('Подпись таблицы', align=WD_ALIGN_PARAGRAPH.LEFT, indent=0, spacing=SINGLE, before=6, after=6, keep=True)
    para_style('Подпись рисунка', align=WD_ALIGN_PARAGRAPH.CENTER, indent=0, spacing=SINGLE, before=6, after=12)
    para_style('Рисунок', align=WD_ALIGN_PARAGRAPH.CENTER, indent=0, spacing=SINGLE, before=12, keep=True)
    para_style('Текст таблицы', size=12, align=WD_ALIGN_PARAGRAPH.LEFT, indent=0, spacing=SINGLE)
    para_style('Источник', align=WD_ALIGN_PARAGRAPH.LEFT)
    para_style('Титул', align=WD_ALIGN_PARAGRAPH.CENTER, indent=0, spacing=SINGLE, size=12)
    para_style('Заголовок содержания', align=WD_ALIGN_PARAGRAPH.CENTER, indent=0, spacing=SINGLE, size=16,
               bold=True, after=18)
    for level, left in ((1, 0), (2, 0.6)):
        para_style('toc %d' % level, align=WD_ALIGN_PARAGRAPH.LEFT, indent=0, left=left, spacing=SINGLE,
                   after=6)

    # Поля, колонтитулы, номера страниц.
    sec = d.sections[0]
    sec.page_width, sec.page_height = Mm(210), Mm(297)
    sec.left_margin, sec.right_margin = Mm(30), Mm(10)
    sec.top_margin, sec.bottom_margin = Mm(20), Mm(25)
    sec.footer_distance = Mm(10)
    sec.different_first_page_header_footer = True

    def field(paragraph, instruction, placeholder=''):
        for kind, text in (('begin', None), ('instr', instruction), ('separate', None), ('text', placeholder),
                           ('end', None)):
            run = paragraph.add_run()
            if kind == 'instr':
                el = OxmlElement('w:instrText')
                el.set(qn('xml:space'), 'preserve')
                el.text = ' %s ' % text
            elif kind == 'text':
                el = OxmlElement('w:t')
                el.text = text
            else:
                el = OxmlElement('w:fldChar')
                el.set(qn('w:fldCharType'), kind)
            run._r.append(el)

    footer = sec.footer.paragraphs[0]
    footer.style = styles['Титул']
    footer.paragraph_format.alignment = WD_ALIGN_PARAGRAPH.CENTER
    field(footer, 'PAGE', '2')
    first = sec.first_page_footer.paragraphs[0]
    first.style = styles['Титул']
    first.add_run(TITLE['cityyear']).font.size = Pt(14)

    def p(text='', style='Normal', size=None, bold=None, align=None, before=None, after=None, left=None,
          keep=None):
        par = d.add_paragraph(style=style)
        if text:
            run = par.add_run(text)
            if size:
                run.font.size = Pt(size)
            if bold is not None:
                run.bold = bold
        f = par.paragraph_format
        if align is not None:
            f.alignment = align
        if before is not None:
            f.space_before = Pt(before)
        if after is not None:
            f.space_after = Pt(after)
        if left is not None:
            f.left_indent = Cm(left)
        if keep is not None:
            f.keep_with_next = keep
        return par

    mark_id = [0]

    def mark(par, name, at_end=False):
        if not marks:
            return
        mark_id[0] += 1
        start, stop = OxmlElement('w:bookmarkStart'), OxmlElement('w:bookmarkEnd')
        start.set(qn('w:id'), str(mark_id[0]))
        start.set(qn('w:name'), name)
        stop.set(qn('w:id'), str(mark_id[0]))
        if at_end:
            par._p.append(start)
            par._p.append(stop)
        else:
            k = 1 if par._p.pPr is not None else 0
            par._p.insert(k, start)
            par._p.insert(k + 1, stop)

    def no_borders(table):
        borders = OxmlElement('w:tblBorders')
        for edge in ('top', 'left', 'bottom', 'right', 'insideH', 'insideV'):
            el = OxmlElement('w:' + edge)
            el.set(qn('w:val'), 'nil')
            borders.append(el)
        table._tbl.tblPr.append(borders)

    def fixed_widths(table, widths_cm):
        layout = OxmlElement('w:tblLayout')
        layout.set(qn('w:type'), 'fixed')
        table._tbl.tblPr.append(layout)
        table.autofit = False
        for k, col in enumerate(table._tbl.tblGrid.findall(qn('w:gridCol'))):
            col.set(qn('w:w'), str(round(widths_cm[k] / 2.54 * 1440)))
        for row in table.rows:
            for k, cell in enumerate(row.cells):
                cell.width = Cm(widths_cm[k])

    # Титульный лист.
    head = d.add_table(rows=1, cols=2)
    no_borders(head)
    fixed_widths(head, [2.3, TEXT_WIDTH - 2.3])
    logo, org = head.rows[0].cells
    for cell in (logo, org):
        cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
    lp = logo.paragraphs[0]
    lp.style = styles['Титул']
    lp.add_run().add_picture(str(HERE / 'tim-logo.png'), width=Cm(2.0))
    org_lines = [('МИНИСТЕРСТВО СЕЛЬСКОГО ХОЗЯЙСТВА РОССИЙСКОЙ ФЕДЕРАЦИИ', True),
                 ('ФЕДЕРАЛЬНОЕ ГОСУДАРСТВЕННОЕ БЮДЖЕТНОЕ ОБРАЗОВАТЕЛЬНОЕ УЧРЕЖДЕНИЕ ВЫСШЕГО ОБРАЗОВАНИЯ', False),
                 ('«РОССИЙСКИЙ ГОСУДАРСТВЕННЫЙ АГРАРНЫЙ УНИВЕРСИТЕТ – МСХА имени К.\u00a0А.\u00a0ТИМИРЯЗЕВА»', True),
                 ('(ФГБОУ ВО РГАУ – МСХА имени К.\u00a0А.\u00a0Тимирязева)', True)]
    for k, (text, bold) in enumerate(org_lines):
        par = org.paragraphs[0] if k == 0 else org.add_paragraph()
        par.style = styles['Титул']
        par.paragraph_format.space_after = Pt(3)
        run = par.add_run(text)
        run.font.size, run.bold = Pt(10), bold
    def bottom_rule(par, val, size):
        """Линия под абзацем во всю его ширину, от левого отступа до правого поля."""
        border = OxmlElement('w:pBdr')
        bottom = OxmlElement('w:bottom')
        for attr, value in (('val', val), ('sz', size), ('space', '1'), ('color', '000000')):
            bottom.set(qn('w:' + attr), value)
        border.append(bottom)
        par._p.get_or_add_pPr().insert_element_before(border, *PPR_AFTER_BORDER)

    rule = p(style='Титул', after=10)
    rule.paragraph_format.space_before = Pt(4)
    bottom_rule(rule, 'double', '6')
    p('Институт экономики и управления', 'Титул')
    p('Кафедра статистики и кибернетики', 'Титул', after=12)
    p('Направление: ' + TITLE['direction'], 'Титул')
    p('Направленность: ' + TITLE['profile'], 'Титул', after=30)
    p('КУРСОВОЙ ПРОЕКТ', 'Титул', size=19, bold=True, after=6)
    p('по дисциплине «%s»' % TITLE['discipline'], 'Титул', size=13, after=12)
    topic = p('на тему «%s»' % TITLE['topic'], 'Титул', size=15, bold=True, after=30)
    topic.paragraph_format.line_spacing = 1.15
    block = [('Выполнил:', 0), ('Студент %s курса группы %s' % (TITLE['course'], TITLE['group']), 0),
             (TITLE['student'], 8), ('Дата регистрации КП', 0), ('на кафедре: ______________________', 8),
             ('Допущен к защите', 0), ('Руководитель:', 6),
             (TITLE['supervisor'] or '_____________________________________', 0),
             ('учёная степень, учёное звание, ФИО', 8), ('Члены комиссии:', 6)]
    for text, after in block:
        par = p(text, 'Титул', align=WD_ALIGN_PARAGRAPH.LEFT, left=8.2, after=after)
        if text.startswith('учёная'):
            par.runs[0].font.size = Pt(10)
        elif text == TITLE['supervisor']:
            bottom_rule(par, 'single', '4')  # руководитель стоит на линии, как в LaTeX-версии
    for _ in range(3):
        p('__________________________   ________', 'Титул', align=WD_ALIGN_PARAGRAPH.LEFT, left=8.2)
        p('учёная степень, учёное звание, ФИО          подпись', 'Титул', align=WD_ALIGN_PARAGRAPH.LEFT,
          left=8.2, size=10, after=4)
    p('Оценка: _____________________________', 'Титул', align=WD_ALIGN_PARAGRAPH.LEFT, left=8.2, before=6, after=6)
    last = p('Дата защиты: _________________________', 'Титул', align=WD_ALIGN_PARAGRAPH.LEFT, left=8.2)
    last.add_run().add_break(WD_BREAK.PAGE)

    # Содержание.
    p('Содержание', 'Заголовок содержания')
    field(p(style='toc 1'), r'TOC \o "1-2" \h \z \u', 'Оглавление обновляется командой «Обновить поле».')

    def text_run(par, text):
        par.add_run(nbsp(text))

    def add_table(i, number, caption, widths, header, body):
        cap = p('Таблица %s — %s' % (number, nbsp(caption)), 'Подпись таблицы')
        total = sum(widths)
        short = len(body) <= SHORT_TABLE
        cuts = [0] + sorted(plan['split'].get(i, [])) + [len(body)]
        for part, (a, b) in enumerate(zip(cuts, cuts[1:])):
            if part:
                cont = p('Продолжение таблицы %s' % number, 'Подпись таблицы')
                cont.paragraph_format.page_break_before = True
            rows = [header] + body[a:b]
            table = d.add_table(rows=len(rows), cols=len(header))
            table.style = styles['Table Grid']
            table.alignment = WD_TABLE_ALIGNMENT.CENTER
            fixed_widths(table, [w / total * TEXT_WIDTH for w in widths])
            for r, row in enumerate(rows):
                tr_pr = table.rows[r]._tr.get_or_add_trPr()
                tr_pr.append(OxmlElement('w:cantSplit'))
                if r == 0:
                    tr_pr.append(OxmlElement('w:tblHeader'))
                for c, value in enumerate(row):
                    par = table.rows[r].cells[c].paragraphs[0]
                    par.style = styles['Текст таблицы']
                    run = par.add_run(nbsp(value))
                    if r == 0:
                        run.bold = True
                    # Заголовок держится за первой строкой, а короткая таблица — целиком
                    # (в Word так задаётся запрет разрыва таблицы).
                    if r == 0 or (short and r < len(rows) - 1):
                        par.paragraph_format.keep_with_next = True
                    if r and c == 0:
                        mark(par, '_kr%d_%d' % (i, a + r - 1))
        spacer = p(style='Normal')
        spacer.paragraph_format.line_spacing = Pt(6)  # воздух после таблицы
        return cap, spacer

    def picture_width(path, share):
        image = Image.from_file(str(path))
        w, h = image.px_width, image.px_height
        width = TEXT_WIDTH * (share or 1.0)
        max_h = 15.0
        if width * h / w > max_h:
            width = max_h * w / h
        return Cm(width)

    def add_figure(number, files, caption, width):
        if len(files) == 1:
            first = par = p(style='Рисунок')
            par.add_run().add_picture(str(HERE / files[0]), width=picture_width(HERE / files[0], width))
        else:
            grid = d.add_table(rows=2, cols=len(files))
            no_borders(grid)
            grid.alignment = WD_TABLE_ALIGNMENT.CENTER
            fixed_widths(grid, [TEXT_WIDTH / len(files)] * len(files))
            for k, f in enumerate(files):
                pic = grid.rows[0].cells[k].paragraphs[0]
                pic.style = styles['Рисунок']
                pic.add_run().add_picture(str(HERE / f), width=Cm(TEXT_WIDTH / len(files) - 0.6))
                lab = grid.rows[1].cells[k].paragraphs[0]
                lab.style = styles['Подпись рисунка']
                lab.paragraph_format.space_before = Pt(2)
                lab.paragraph_format.space_after = Pt(0)
                lab.paragraph_format.keep_with_next = True
                lab.add_run(PANEL[k] + ')')
            first = grid.rows[0].cells[0].paragraphs[0]
        return first, p('Рисунок %s — %s' % (number, nbsp(caption)), 'Подпись рисунка')

    def emit_block(i):
        b = doc[i]
        kind = b[0]
        if kind in ('intro', 'conclusion', 'bib', 'appendix'):
            first = last = d.add_heading(b[1], level=1)
            if kind == 'bib':
                for k, s in enumerate(sources, 1):
                    last = p(style='Источник')
                    text_run(last, '%d. %s' % (k, s))
        elif kind == 'chapter':
            first = last = d.add_heading('Глава %d. %s' % (b[1], b[2]), level=1)
        elif kind == 'section':
            first = last = d.add_heading('%s. %s' % (b[1], b[2]), level=2)
        elif kind == 'appendix_section':
            first = last = d.add_heading(b[1], level=2)
        elif kind == 'p':
            first = last = p()
            text_run(first, b[1])
        elif kind in ('ul', 'ol'):
            items = []
            for k, item in enumerate(b[1], 1):
                items.append(p())
                text_run(items[-1], ('– ' if kind == 'ul' else '%d. ' % k) + item)
            first, last = items[0], items[-1]
        elif kind == 'table':
            first, last = add_table(i, *b[1:])
        else:  # figure
            first, last = add_figure(*b[1:])
        mark(first, '_kb%ds' % i)
        mark(last, '_kb%de' % i, at_end=True)

    # Объект, перенесённый планом, выводится сразу после своего абзаца-якоря.
    plan = plan or {'after': {}, 'split': {}}
    followers = {}
    for obj, anchor in sorted(plan['after'].items()):
        followers.setdefault(anchor, []).append(obj)
    emitted = []
    for i in range(len(doc)):
        if i not in plan['after']:
            emit_block(i)
            emitted.append(i)
        for obj in followers.get(i, []):
            emit_block(obj)
            emitted.append(obj)

    props = d.core_properties
    props.title = TITLE['topic']
    props.author = TITLE['student']
    props.subject = 'Курсовой проект по дисциплине «%s»' % TITLE['discipline']
    props.language = 'ru-RU'
    props.comments = 'Создано build_report.py из content.md'
    d.save(path)
    return emitted


UNO_FINALIZE = r'''
import json, subprocess, sys, time, uno
from com.sun.star.beans import PropertyValue
src, out_docx, out_pdf, profile, out_json = sys.argv[1:6]
def prop(name, value):
    p = PropertyValue(); p.Name = name; p.Value = value; return p
port = 2193
office = subprocess.Popen(['soffice', '--headless', '--invisible', '--norestore', '--nologo', '--nodefault',
                           '-env:UserInstallation=' + uno.systemPathToFileUrl(profile),
                           '--accept=socket,host=127.0.0.1,port=%d;urp;' % port],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
local = uno.getComponentContext()
resolver = local.ServiceManager.createInstanceWithContext('com.sun.star.bridge.UnoUrlResolver', local)
for _ in range(120):
    try:
        ctx = resolver.resolve('uno:socket,host=127.0.0.1,port=%d;urp;StarOffice.ComponentContext' % port)
        break
    except Exception:
        time.sleep(0.5)
else:
    office.kill(); sys.exit('LibreOffice не запустился')
desktop = ctx.ServiceManager.createInstanceWithContext('com.sun.star.frame.Desktop', ctx)
doc = desktop.loadComponentFromURL(uno.systemPathToFileUrl(src), '_blank', 0, (prop('Hidden', True),))
for _ in range(2):
    indexes = doc.getDocumentIndexes()
    for i in range(indexes.getCount()):
        indexes.getByIndex(i).update()
    doc.refresh()
# Замер вёрстки: страница и вертикальная координата (0,01 мм) каждой закладки _k…
# и первой/последней строки каждой страницы. Затем закладки удаляются.
cursor = doc.getCurrentController().getViewCursor()
marks = doc.getBookmarks()
found = {}
for name in marks.getElementNames():
    if name.startswith('_k'):
        cursor.gotoRange(marks.getByName(name).getAnchor().getStart(), False)
        found[name] = [cursor.getPage(), cursor.getPosition().Y]
cursor.jumpToLastPage()
pages = []
for page in range(1, cursor.getPage() + 1):
    cursor.jumpToPage(page); cursor.jumpToStartOfPage(); top = cursor.getPosition().Y
    cursor.jumpToEndOfPage(); pages.append([page, top, cursor.getPosition().Y])
for name in found:
    mark = marks.getByName(name)
    mark.getAnchor().getText().removeTextContent(mark)
doc.storeToURL(uno.systemPathToFileUrl(out_docx), (prop('FilterName', 'MS Word 2007 XML'),))
doc.storeToURL(uno.systemPathToFileUrl(out_pdf), (prop('FilterName', 'writer_pdf_Export'),))
with open(out_json, 'w', encoding='utf-8') as f:
    json.dump({'marks': found, 'pages': pages}, f)
doc.close(True)
try:
    desktop.terminate()
except Exception:
    pass
office.wait(timeout=60)
'''

# Вертикальные размеры Word-версии в 0,01 мм: строка основного текста (14 пт,
# полуторный интервал), подпись рисунка с отступом после, воздух после таблицы,
# отступ 6/12 пт и высота области текста A4 при полях 20 и 25 мм.
LINE, CAPTION_TAIL, SPACER, PT6, PT12, BODY = 852, 568 + 423, 212, 212, 423, 25200
GAP_MIN = 4 * LINE   # меньшую дыру внизу страницы не трогаем
TAIL = {'p': LINE, 'ul': LINE, 'ol': LINE, 'figure': CAPTION_TAIL, 'table': SPACER}
MAX_PASSES = 5


def plan_docx(doc, emitted, meas, plan):
    # Дополняет план вёрстки Word по замеру LibreOffice и возвращает описание правок.
    #
    # Рисунок и короткая таблица неделимы. Если такой объект не поместился и оставил
    # внизу страницы дыру, его ставят после более раннего абзаца, где он помещается,
    # но не выше первой ссылки на него. Если такого абзаца нет, объект переносят за
    # несколько следующих абзацев, и они заполняют дыру (как плавающий объект в LaTeX).
    # Длинная таблица переносится, а над её продолжением ставится «Продолжение таблицы N».
    # В одной главе за проход исправляется только первый случай: правка сдвигает всё,
    # что идёт после неё, а главы начинаются с новой страницы и друг на друга не влияют.
    marks, pages = meas['marks'], meas['pages']
    steps = sorted(b[1] - a[1] for a, b in zip(pages, pages[1:]))
    stride = steps[len(steps) // 2]
    offsets = sorted(top - (page - 1) * stride for page, top, _ in pages)
    origin = offsets[len(offsets) // 2]

    def org(page):
        return origin + (page - 1) * stride

    def at(name):
        return tuple(marks[name]) if name in marks else None

    def start(i):
        return at('_kb%ds' % i)

    def end(i):
        return at('_kb%de' % i)

    def kind(i):
        return doc[i][0]

    def free_after(i):
        page, y = end(i)
        return BODY - (y + TAIL.get(kind(i), LINE) - org(page))

    def span(a, b):
        (pa, ya), (pb, yb) = a, b
        if pa == pb:
            return yb - ya
        return (org(pa) + BODY - ya) + (yb - org(pb)) + BODY * (pb - pa - 1)

    def extent(i):
        if kind(i) == 'figure':
            return span(start(i), end(i)) + CAPTION_TAIL + PT12
        return span(start(i), end(i)) + SPACER + PT6

    def label(i):
        return ('рисунок ' if kind(i) == 'figure' else 'таблица ') + doc[i][1]

    first_ref = {}
    for i, b in enumerate(doc):
        for kind_, number in object_refs(block_text(b)):
            first_ref.setdefault((kind_, number), i)

    chapter_of, chapter = {}, 0
    for i, b in enumerate(doc):
        if b[0] in ('intro', 'chapter', 'conclusion', 'bib', 'appendix'):
            chapter += 1
        chapter_of[i] = chapter

    changes, fixed = [], set()
    for k, o in enumerate(emitted):
        if chapter_of[o] in fixed or kind(o) not in ('figure', 'table') or start(o) is None:
            continue
        if kind(o) == 'table' and len(doc[o][5]) > SHORT_TABLE:
            rows = [at('_kr%d_%d' % (o, r)) for r in range(len(doc[o][5]))]
            splits = plan['split'].setdefault(o, [])
            for r in range(1, len(rows)):
                if rows[r] and rows[r - 1] and rows[r][0] > rows[r - 1][0] and r not in splits:
                    # В продолжении не меньше двух строк: одинокая строка на новой странице некрасива.
                    if len(rows) - r < 2 and len(rows) - 2 > max(splits, default=0):
                        r = len(rows) - 2
                    if r not in splits:
                        splits.append(r)
                        changes.append('таблица %s: «Продолжение таблицы» со строки %d' % (doc[o][1], r + 1))
                        fixed.add(chapter_of[o])
                    break
            continue
        if o in plan['after'] or k == 0:
            continue
        prev = emitted[k - 1]
        if kind(prev) not in ('p', 'ul', 'ol', 'table', 'figure') or end(prev) is None:
            continue
        gap = free_after(prev)
        pushed = start(o)[0] > end(prev)[0]
        if kind(o) == 'table':
            rows = [at('_kr%d_%d' % (o, r)) for r in range(len(doc[o][5]))]
            broken = len({row[0] for row in rows if row} | {start(o)[0]}) > 1
        else:
            broken = False
        if not (broken or (pushed and gap >= GAP_MIN)):
            continue
        need = extent(o)
        target, how = None, ''
        ref = first_ref.get(('figure' if kind(o) == 'figure' else 'table', doc[o][1]), o)
        j = k - 1
        while j > 0 and kind(emitted[j]) == 'p' and emitted[j] > ref:
            candidate = emitted[j - 1]
            if kind(candidate) != 'p' or candidate < ref:
                break
            if need <= free_after(candidate) - 100:
                target, how = candidate, 'поставлен раньше, сразу после абзаца со ссылкой' if candidate == ref \
                    else 'поставлен на %d абз. раньше' % (k - j)
                break
            j -= 1
        if target is None:
            filled, moved = 0, 0
            for c in emitted[k + 1:]:
                if kind(c) != 'p' or start(c) is None:
                    break
                filled += span(start(c), end(c)) + LINE
                target, moved = c, moved + 1
                if filled >= gap - LINE:
                    break
            how = 'перенесён за %d абз., текст заполнил дыру' % moved
        if target is not None:
            plan['after'][o] = target
            changes.append('%s %s' % (label(o), how))
            fixed.add(chapter_of[o])
    return changes


def uno_python():
    for candidate in (sys.executable, '/usr/bin/python3', '/usr/lib/libreoffice/program/python',
                      'C:/Program Files/LibreOffice/program/python.exe'):
        if candidate and Path(candidate).exists():
            ok = subprocess.run([candidate, '-c', 'import uno'], capture_output=True).returncode == 0
            if ok:
                return candidate
    return None


def finalize_docx(doc, sources):
    # Собирает Word-версию через LibreOffice: заполняет оглавление, измеряет вёрстку,
    # исправляет дыры перед рисунками и переносы таблиц, сохраняет .docx и PDF.
    python = uno_python()
    if not python or not shutil.which('soffice'):
        print('LibreOffice с Python-UNO не найден: оглавление Word-версии обновится в Word («Обновить поле»).')
        build_docx(doc, sources, DOCX)
        return False
    plan = {'after': {}, 'split': {}}
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        script, raw = tmp / 'finalize.py', tmp / 'raw.docx'
        out_docx, out_pdf, out_json = tmp / 'final.docx', tmp / 'final.pdf', tmp / 'layout.json'
        script.write_text(UNO_FINALIZE, encoding='utf-8')
        for attempt in range(1, MAX_PASSES + 1):
            emitted = build_docx(doc, sources, raw, plan, marks=True)
            subprocess.run([python, str(script), str(raw), str(out_docx), str(out_pdf), str(tmp / 'profile'),
                            str(out_json)], check=True, timeout=600)
            if attempt == MAX_PASSES:
                break
            changes = plan_docx(doc, emitted, json.loads(out_json.read_text(encoding='utf-8')), plan)
            if not changes:
                break
            for change in changes:
                print('  Вёрстка Word:', change)
        shutil.copyfile(out_docx, DOCX)
        shutil.copyfile(out_pdf, DOCX_PDF)
    return True


# --------------------------------------------------------------------------- запуск

def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--pdf', action='store_true', help='собрать main.pdf и PDF из Word-версии')
    parser.add_argument('--check', action='store_true', help='только проверить content.md')
    args = parser.parse_args()

    try:
        doc, sources, errors, warnings = structure(parse(SOURCE.read_text(encoding='utf-8')))
    except ContentError as error:
        sys.exit(f'content.md: {error}')
    for w in warnings:
        print('Предупреждение:', w)
    if errors:
        sys.exit('Ошибки в content.md:\n  ' + '\n  '.join(errors))
    chapters = sum(1 for b in doc if b[0] == 'chapter')
    tables = sum(1 for b in doc if b[0] == 'table')
    figures = sum(1 for b in doc if b[0] == 'figure')
    print(f'content.md: глав {chapters}, таблиц {tables}, рисунков {figures}, источников {len(sources)}')
    if args.check:
        return

    TEX.write_text(build_tex(doc, sources), encoding='utf-8')
    print('Записан', TEX.name)
    if args.pdf:
        if finalize_docx(doc, sources):
            print('Записаны', DOCX.name, 'и', DOCX_PDF.name)
    else:
        build_docx(doc, sources, DOCX)
        print('Записан', DOCX.name, '(оглавление заполнится при сборке с --pdf или в Word)')
    if args.pdf:
        issues = run_xelatex()
        print('Записан main.pdf' + (f'; замечаний XeLaTeX: {len(issues)}' if issues else ''))
        for issue in issues:
            print('  ', issue)


if __name__ == '__main__':
    main()
