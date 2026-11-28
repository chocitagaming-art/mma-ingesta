"""Summary cleanup for the news scraper [i4].

Marca's RSS (rss/combates-ufc.xml) ends every <description> with
``&nbsp;<a href="..."> Leer </a>`` plus a tracking pixel. After stripping the
tags the old code saved ``...deportiva&nbsp; Leer`` raw: 347 of 347 Marca rows
in ``news`` carried it, and HTML entities such as ``&#039;`` stayed encoded.
The fixture below is a real entry from the live feed (27-nov-2026). No network.
"""
from __future__ import annotations

import feedparser
import pytest

from src.scrapers import news

MARCA_ITEM = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/"><channel>
<title>UFC // marca</title><link>https://www.marca.com</link>
<description><![CDATA[UFC // marca]]></description>
<item>
<title><![CDATA[Topuria rebaja tensiones con Pimblett]]></title>
<link>https://www.marca.com/combates-ufc/2026/11/27/topuria-rebaja-tensiones-pimblett-persona-corriente-educada.html</link>
<description><![CDATA[&#039;El Matador&#039; ha reconocido que la rivalidad que mantiene con el peleador inglés es meramente deportiva&nbsp;<a href="https://www.marca.com/combates-ufc/2026/11/27/topuria-rebaja-tensiones-pimblett-persona-corriente-educada.html"> Leer </a><img src="http://secure-uk.imrworldwide.com/cgi-bin/m?cid=es-widgetueditorial&amp;cg=rss-marca&amp;ci=es-widgetueditorial&amp;si=https://objetos.estaticos-marca.com/rss/combates-ufc.xml" alt=""/>]]></description>
<pubDate>Fri, 27 Nov 2026 18:30:00 +0100</pubDate>
</item>
</channel></rss>"""


def _marca_entry():
    parsed = feedparser.parse(MARCA_ITEM.encode("utf-8"))
    return parsed.entries[0]


def test_resumen_real_de_marca_sale_sin_leer_ni_entidades():
    article = news._entry_to_article("Marca", _marca_entry())
    assert article.summary == (
        "'El Matador' ha reconocido que la rivalidad que mantiene con el "
        "peleador inglés es meramente deportiva"
    )


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Texto de la noticia&nbsp; Leer", "Texto de la noticia"),
        ("Texto de la noticia\xa0 Leer ", "Texto de la noticia"),
        ("Texto de la noticia Leer más", "Texto de la noticia"),
        ("Texto de la noticia&nbsp;Leer m&aacute;s", "Texto de la noticia"),
        ("Texto de la noticia. Leer", "Texto de la noticia."),
        ("Texto &amp; m&aacute;s texto", "Texto & más texto"),
        # Real (27-nov-2026): Marca double-escapes some nbsp before the link.
        (
            "su trayectoria en la UFC&amp;nbsp;&nbsp;<a href=\"https://www.marca.com/x.html\"> Leer </a>",
            "su trayectoria en la UFC",
        ),
    ],
)
def test_clean_summary_quita_el_leer_final_y_decodifica(raw, expected):
    assert news._clean_summary(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "Hay que leer entre líneas lo que dijo Topuria",
        "Topuria pide a sus fans: Leer el contrato antes de firmar",
        "Un libro para Leerlo",
    ],
)
def test_clean_summary_no_toca_leer_en_medio_ni_palabras_que_lo_contienen(raw):
    assert news._clean_summary(raw) == raw


def test_clean_summary_que_solo_tiene_leer_queda_vacio():
    assert news._clean_summary("&nbsp;<a href='x'> Leer </a>") is None


def test_clean_summary_quita_etiquetas_que_llegan_escapadas():
    # Real case (news 837, 28-nov): Marca sent the link escaped, so it only
    # became a tag after unescape and stayed glued to the summary.
    raw = "tras su traspiés en el UFC Casa Blanca&lt;a href=&quot; &quot;&gt; &lt;/a&gt;"
    assert news._clean_summary(raw) == "tras su traspiés en el UFC Casa Blanca"


def test_clean_summary_quita_leer_dentro_de_un_enlace_escapado():
    raw = "Holloway avisa&nbsp; &lt;a href=&quot;https://marca.com/x&quot;&gt;Leer&lt;/a&gt;"
    assert news._clean_summary(raw) == "Holloway avisa"
