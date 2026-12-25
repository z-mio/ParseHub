import re
from dataclasses import dataclass
from enum import IntEnum
from html import unescape
from typing import Any, cast

import httpx
import json5
from bs4 import BeautifulSoup, Tag
from markdownify import MarkdownConverter

from ..errors import ContentUnavailableError, UnsupportedError
from ..utils.helpers import UA


class WXItemShowType(IntEnum):
    """页面数据里的 ``item_show_type``, 决定正文与媒体的取值位置."""

    ARTICLE = 0
    """公众号文章"""
    IMAGE = 8
    """图文"""
    TEXT = 10
    """纯文本"""


_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")
_BREAK_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_IMG_SRC_RE = re.compile(r"<img[^>]*?\bdata-src\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)
#: 页面数据用 '0' * 1 这类写法做隐式类型转换, 不是合法的 JSON5 值
_IMPLICIT_INT_RE = re.compile(r"('[^'\n]*'|\"[^\"\n]*\")\s*\*\s*1(?![.\d])")
_PAYLOAD_NAME = "cgiDataNew"
_BACKGROUND_VALUE_RE = re.compile(r"background(?:-color)?\s*:\s*([^;]+)", re.IGNORECASE)
_MONOSPACE_FONT_RE = re.compile(r"font-family\s*:[^;]*(?:consolas|courier|monaco|menlo|mono)", re.IGNORECASE)


def _has_monospace_font(el: Tag) -> bool:
    return any(_MONOSPACE_FONT_RE.search(str(node.get("style", "") or "")) for node in [el, *el.find_all(True)])


def _monospace_coverage(el: Tag) -> float:
    if _MONOSPACE_FONT_RE.search(str(el.get("style", "") or "")):
        return 1.0
    total = len(el.get_text().strip())
    if not total:
        return 0.0
    monospace = sum(
        len(node.get_text().strip())
        for node in el.find_all(True)
        if _MONOSPACE_FONT_RE.search(str(node.get("style", "") or ""))
    )
    return min(1.0, monospace / total)


def _has_nonwhite_background(el: Tag) -> bool:
    match = _BACKGROUND_VALUE_RE.search(str(el.get("style", "") or ""))
    if not match:
        return False
    value = match.group(1).strip().lower()
    if value in {"transparent", "white", "#fff", "#ffffff"}:
        return False
    rgb = re.match(r"rgba?\((\d+)[,\s]+(\d+)[,\s]+(\d+)", value)
    return not (rgb and all(int(channel) > 248 for channel in rgb.groups()))


def _is_visual_code_paragraph(el: Tag) -> bool:
    """识别微信正文里用灰底段落 + 等宽字体模拟的代码块行."""
    return el.name == "p" and _has_nonwhite_background(el) and _monospace_coverage(el) >= 0.8


def _is_visual_code_blank(el: Tag) -> bool:
    return (
        el.name == "p"
        and not el.get_text().strip()
        and _has_nonwhite_background(el)
        and _has_monospace_font(el)
    )


def _normalize_pre_blocks(soup: BeautifulSoup) -> None:
    """还原编辑器藏在 ``pre`` 结构里的原始代码行."""
    for pre in soup.find_all("pre"):
        raw_code = pre.select_one("code[data-raw-code]")
        if raw_code and raw_code.get("data-raw-code"):
            pre.clear()
            pre.string = str(raw_code["data-raw-code"])
            continue

        code_lines = pre.find_all("code", recursive=False)
        if len(code_lines) > 1:
            pre.clear()
            pre.string = "\n".join(line.get_text().replace("\xa0", " ").rstrip() for line in code_lines)


def _normalize_visual_code_blocks(soup: BeautifulSoup) -> None:
    """把微信编辑器用普通段落模拟的代码块还原为 ``pre``."""
    for paragraph in list(soup.find_all("p")):
        if paragraph.parent is None or not _is_visual_code_paragraph(paragraph):
            continue
        group = [paragraph]
        while (following := group[-1].find_next_sibling()) is not None and (
            _is_visual_code_paragraph(following) or _is_visual_code_blank(following)
        ):
            group.append(following)

        pre = soup.new_tag("pre")
        pre.string = "\n".join(line.get_text().replace("\xa0", " ").rstrip() for line in group).rstrip()
        group[0].insert_before(pre)
        for line in group:
            line.extract()


def _normalize_wechat_html(source: str) -> str:
    """把微信编辑器生成的非标准正文 HTML 归一化后再交给 markdownify."""
    soup = BeautifulSoup(source, "html.parser")
    _normalize_pre_blocks(soup)
    _normalize_visual_code_blocks(soup)
    return str(soup)


def _load_payload(html: str) -> dict[str, Any]:
    """解析 ``window.cgiDataNew`` 为字典.

    数据在 script 标签里, 是 JS 对象字面量 (键无引号、单引号字符串、尾随逗号),
    用 json5 解析, 只需去掉两处 JS 语法.
    """
    scripts = [s.text for s in BeautifulSoup(html, "lxml").find_all("script") if _PAYLOAD_NAME in s.text]
    if not scripts:
        raise ContentUnavailableError(f"未找到 {_PAYLOAD_NAME} 数据")

    text = scripts[0].split(_PAYLOAD_NAME, 1)[1]
    text = _IMPLICIT_INT_RE.sub(r"\1", text)
    text = text[text.index("{") :]
    return cast(dict[str, Any], json5.loads(text, consume_trailing=False))


def _to_text(source: Any) -> str:
    """正文片段转纯文本, 兼容本身就是纯文本的情况."""
    if not isinstance(source, str) or not source:
        return ""
    return unescape(_TAG_RE.sub("", _BREAK_RE.sub("\n", unescape(source)))).strip()


def _collect_photos(data: dict[str, Any]) -> list[str]:
    """图片消息的图片地址, 取原始图 ``watermark_info.cdn_url``, 缺失时退回 ``cdn_url``."""
    entries = data.get("picture_page_info_list") or []
    return [
        url
        for e in entries
        if isinstance(e, dict)
        for url in [(e.get("watermark_info") or {}).get("cdn_url") or e.get("cdn_url")]
        if url
    ]


class WXConverter(MarkdownConverter):
    """把正文 HTML 转为 markdown, 图片地址取自 ``data-src``."""

    def convert_br(self, el: Any, text: Any, parent_tags: Any) -> str:
        if "pre" in parent_tags:
            return "\n"
        return cast(str, super().convert_br(el, text, parent_tags))  # type: ignore[misc]

    def convert_pre(self, el: Any, text: Any, parent_tags: Any) -> str:
        return cast(str, super().convert_pre(el, text.replace("\xa0", " "), parent_tags))  # type: ignore[misc]

    def convert_td(self, el: Any, text: Any, parent_tags: Any) -> str:
        return cast(str, super().convert_td(el, text.replace("|", r"\|"), parent_tags))  # type: ignore[misc]

    def convert_th(self, el: Any, text: Any, parent_tags: Any) -> str:
        return cast(str, super().convert_th(el, text.replace("|", r"\|"), parent_tags))  # type: ignore[misc]

    def convert_img(self, el: Any, text: Any, parent_tags: Any) -> str:
        alt = el.attrs.get("alt", None) or ""
        src = el.attrs.get("data-src", None) or el.attrs.get("src", None) or ""
        title = el.attrs.get("title", None) or ""
        title_part = ' "{}"'.format(title.replace('"', r"\"")) if title else ""
        options = cast(dict[str, Any], getattr(self, "options"))  # noqa: B009
        if "_inline" in parent_tags and el.parent.name not in options["keep_inline_images_in"]:
            return alt

        return f"![{alt}]({src}{title_part})"


@dataclass
class WX:
    """微信文章的解析结果.

    Attributes:
        item_show_type: 内容形态
        title: 标题
        markdown_content: markdown 正文, 仅图文形态有值
        imgs: 正文内的图片地址
        text_content: 纯文本正文
        photos: 图片消息的图片地址, 仅图片形态有值
    """

    item_show_type: WXItemShowType
    title: str
    markdown_content: str
    imgs: list[str]
    text_content: str
    photos: list[str]

    @staticmethod
    async def parse(url: str, proxy: str | None = None) -> "WX":
        async with httpx.AsyncClient(proxy=proxy) as client:
            response = await client.get(url, headers={"User-Agent": UA})
        response.raise_for_status()
        return WX._parse_data(response.text)

    @classmethod
    def _parse_data(cls, html: str) -> "WX":
        data = _load_payload(html)
        try:
            item_show_type = WXItemShowType(int(data["item_show_type"]))
        except (KeyError, TypeError, ValueError) as e:
            raise UnsupportedError(f"内容类型: {data.get('item_show_type')!r}") from e

        match item_show_type:
            case WXItemShowType.ARTICLE:
                source = data.get("content_noencode") or ""
                return cls(
                    item_show_type=item_show_type,
                    title=data.get("title") or "",
                    markdown_content=WXConverter(heading_style="ATX").convert(_normalize_wechat_html(source)),
                    imgs=_IMG_SRC_RE.findall(source),
                    text_content=_to_text(source),
                    photos=[],
                )
            case WXItemShowType.TEXT:
                return cls(
                    item_show_type=item_show_type,
                    title="",
                    markdown_content="",
                    imgs=[],
                    text_content=_to_text((data.get("text_page_info") or {}).get("content_noencode")),
                    photos=[],
                )
            case WXItemShowType.IMAGE:
                return cls(
                    item_show_type=item_show_type,
                    title=data.get("title") or "",
                    markdown_content="",
                    imgs=[],
                    text_content=_to_text(data.get("content_noencode")),
                    photos=_collect_photos(data),
                )


__all__ = ["WX", "WXConverter", "WXItemShowType"]
