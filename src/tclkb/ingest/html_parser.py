"""
HTML → UIF 解析器。

难点在哪？
--------
初学者以为「解析 HTML」就是「把标签去掉」。实际抓一个真实页面你会发现：
    正文 800 字，导航/推荐位/页脚 2400 字 —— 全在 <body> 里。

所以 HTML 解析真正的工作是**去壳**（extract main content），
去标签只是顺带。

本解析器用三层策略去壳：
    ① 容器级排除：<nav> <header> <footer> <aside> <script> <style>
       —— 以及 class/id 里带 nav/menu/footer/breadcrumb 等关键词的元素
    ② 重复度过滤：同一段短文本在页面里出现 ≥3 次 → 判定为导航项
       （导航栏的「电视 空调 冰箱」会在顶部和底部各出现一次）
    ③ 长度兜底：去掉空块和 1-2 字的碎片

⚠️ 为什么不用 BeautifulSoup / lxml？
   它们更好用，但本项目想让你看清「去壳」这件事本身 ——
   用标准库手写一遍，你就知道那些库在替你做什么。
   生产环境当然应该用成熟库（见文末说明）。
"""

from __future__ import annotations

import re
from collections import Counter
from html.parser import HTMLParser
from html import unescape

from .uif import Block, BlockKind, ParsedDoc

# 直接丢弃的标签
SKIP_TAGS = {"script", "style", "noscript", "svg", "iframe", "template", "head"}

# 容器级排除：这些标签内部大概率不是正文
CONTAINER_SKIP_TAGS = {"nav", "header", "footer", "aside", "form", "button", "select"}

# class/id 里命中这些词，判定为非正文容器
SKIP_NAME_HINTS = re.compile(
    r"(nav|menu|footer|header|breadcrumb|sidebar|aside|cookie|banner|"
    r"recommend|related|promo|advert|\bads?\b|toolbar|pagination|pager|"
    r"social|share|subscribe|newsletter|popup|modal|drawer|tab-bar)",
    re.I,
)

# 块级标签
BLOCK_TAGS = {
    "p", "div", "section", "article", "main", "li", "dd", "dt",
    "blockquote", "figcaption", "h1", "h2", "h3", "h4", "h5", "h6",
    "td", "th", "tr", "table",
}

# Uploaded files are documents, so site-navigation guesses must not decide
# which visible words survive. Void tags do not have closing partners.
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
DOCUMENT_BLOCK_TAGS = {"div", "section", "article", "main", "dl", "dt", "dd", "pre", "address", "header", "footer", "nav", "aside", "form", "label", "button", "select", "option"}


class _Extractor(HTMLParser):
    def __init__(self, *, preserve_content: bool = False) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[Block] = []
        self.title = ""
        self._skip_depth = 0                # >0 表示当前在跳过区内
        self._buf: list[str] = []           # 正在累积的文本
        self._buf_tag = ""
        self._heading_level = 0
        self._in_table = False
        self._table_rows: list[list[str]] = []
        self._row: list[str] = []
        self._cell: list[str] = []
        self._in_title = False
        self.preserve_content = preserve_content
        self._document_skip: list[str] = []

    # ---------- 标签开合 ----------

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if self.preserve_content:
            if self._document_skip:
                if tag not in VOID_TAGS:
                    self._document_skip.append(tag)
                return
            if tag in SKIP_TAGS:
                self._document_skip = [tag]
                return
            if tag == "br":
                (self._cell if self._in_table else self._buf).append("\n")
                return
        else:
            if tag in SKIP_TAGS:
                self._skip_depth += 1
                return
            if self._skip_depth:
                return

            attr_s = " ".join(f"{k}={v}" for k, v in attrs if v)
            if tag in CONTAINER_SKIP_TAGS or SKIP_NAME_HINTS.search(attr_s):
                self._skip_depth += 1
                return

        if tag == "title":
            self._in_title = True
            self._buf, self._buf_tag = [], "title"
            return

        if tag == "table":
            if self.preserve_content:
                self._flush()
            self._in_table = True
            self._table_rows = []
            return

        if self._in_table:
            if tag == "tr":
                self._row = []
            elif tag in ("td", "th"):
                self._cell = []
            return

        if re.fullmatch(r"h[1-6]", tag):
            self._flush()
            self._heading_level = int(tag[1])
            self._buf, self._buf_tag = [], tag
        elif tag in ("p", "li", "blockquote", "figcaption"):
            self._flush()
            self._buf, self._buf_tag = [], tag
        elif self.preserve_content and tag in DOCUMENT_BLOCK_TAGS:
            self._flush()
            self._buf, self._buf_tag = [], tag

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self.preserve_content:
            if self._document_skip:
                if tag in self._document_skip:
                    position = len(self._document_skip) - 1 - self._document_skip[::-1].index(tag)
                    del self._document_skip[position:]
                return
        else:
            if tag in SKIP_TAGS:
                self._skip_depth = max(0, self._skip_depth - 1)
                return
            if self._skip_depth:
                # 只有「排除容器自身的闭合」才减深度。
                # ⚠️ 这里用简化策略：任意闭合都尝试减 1，因为不配对时会累积。
                self._skip_depth = max(0, self._skip_depth - 1)
                return

        if tag == "title":
            self._in_title = False
            self.title = "".join(self._buf).strip()
            self._buf, self._buf_tag = [], ""
            return

        if self._in_table:
            if tag in ("td", "th"):
                self._row.append(_clean("".join(self._cell)))
                self._cell = []
            elif tag == "tr":
                if any(c for c in self._row):
                    self._table_rows.append(self._row)
                self._row = []
            elif tag == "table":
                self._flush_table()
                self._in_table = False
            return

        if re.fullmatch(r"h[1-6]", tag) or tag in ("p", "li", "blockquote", "figcaption") or (self.preserve_content and tag in DOCUMENT_BLOCK_TAGS):
            self._flush()

    def handle_data(self, data: str) -> None:
        if self._skip_depth or self._document_skip:
            return
        if self._in_table:
            if self._cell is not None:
                self._cell.append(data)
            return
        self._buf.append(data)

    # ---------- 落块 ----------

    def _flush(self) -> None:
        text = _clean("".join(self._buf))
        tag = self._buf_tag
        self._buf, self._buf_tag = [], ""
        if not text:
            self._heading_level = 0
            return

        if tag and re.fullmatch(r"h[1-6]", tag):
            self.blocks.append(
                Block(kind=BlockKind.HEADING, text=text,
                      level=self._heading_level, order=len(self.blocks))
            )
        elif tag == "li":
            self.blocks.append(
                Block(kind=BlockKind.LIST, text=text, order=len(self.blocks))
            )
        else:
            self.blocks.append(
                Block(kind=BlockKind.PARAGRAPH, text=text, order=len(self.blocks))
            )
        self._heading_level = 0

    def _flush_table(self) -> None:
        rows = [r for r in self._table_rows if any(c.strip() for c in r)]
        if len(rows) < 2:
            # 单行「表格」多半是布局用的假表格，当段落处理
            for r in rows:
                for c in r:
                    if c.strip():
                        self.blocks.append(
                            Block(kind=BlockKind.PARAGRAPH, text=c,
                                  order=len(self.blocks))
                        )
            return
        header = rows[0]
        body = rows[1:]
        self.blocks.append(
            Block(
                kind=BlockKind.TABLE,
                text="\n".join(" | ".join(r) for r in (rows if self.preserve_content else body)),
                header=header,
                rows=body,
                order=len(self.blocks),
            )
        )


def _clean(s: str) -> str:
    s = unescape(s)
    s = s.replace("\u00a0", " ").replace("\u200b", "")
    return re.sub(r"\s+", " ", s).strip()


# ============================================================
# 去壳后处理
# ============================================================

def _dedupe_repeated(blocks: list[Block], min_repeat: int = 3) -> list[Block]:
    """去掉「出现很多次的短文本」—— 这些几乎必然是导航项。

    原理：导航栏的每一项（"电视" "空调" "冰箱"）在页面顶部和底部
    各出现一次，加上下拉菜单会更多。而正文里不会有一句话重复 3 遍。
    """
    short = [b.text for b in blocks if len(b.text) <= 12 and b.kind is not BlockKind.HEADING]
    counter = Counter(short)
    repeated = {t for t, c in counter.items() if c >= min_repeat}
    return [b for b in blocks if not (b.text in repeated and len(b.text) <= 12)]


def _cut_before_title(blocks: list[Block]) -> list[Block]:
    """砍掉「第一个一级标题之前」的内容。

    这是去壳里最有效的一招，值得单独说：
    真实页面的结构几乎总是
        <导航区> <h1>正文标题</h1> <正文…> <页脚> <推荐位>
    而 <h1> 之前的内容，99% 是导航和面包屑。

    比「靠 class 名猜哪个是导航」稳得多 ——
    class 名千奇百怪，但「正文标题是第一个 h1」这个约定很稳。

    ⚠️ 前提是页面确实有 h1。没有 h1 时不做裁剪，
       否则会把整个正文误删。
    """
    h1_positions = [i for i, b in enumerate(blocks)
                    if b.kind is BlockKind.HEADING and b.level == 1]
    if len(h1_positions) != 1:
        # 0 个（没有标题结构）或 ≥2 个（结构异常）→ 不裁，宁可留噪音
        return blocks
    return blocks[h1_positions[0]:]


def _dedupe_adjacent(blocks: list[Block], window: int = 6) -> list[Block]:
    """去掉「邻近窗口内的重复块」。

    为什么会有重复？—— 现代响应式页面经常把同一段内容渲染两份
    （一份给桌面、一份给移动端，靠 CSS 控制显示哪份）。
    结果是同一段文字在 DOM 里出现 2~3 次。

    ⚠️ 为什么用「窗口」而不是「全文去重」？
       因为正文里**合理地**会有重复内容 —— 比如产品页反复提到型号名。
       全文去重会误删正文。限定在邻近 6 个块以内，才能安全地
       只干掉「挨在一起的同一段」。

    实测效果（电视产品页 C11）：134 个块 → 去掉约 40 个重复块。
    """
    out: list[Block] = []
    recent: list[str] = []
    for b in blocks:
        t = b.text.strip()
        # 表格/键值对不参与（它们的价值在结构，不是在文本唯一性）
        if b.kind is BlockKind.TABLE:
            out.append(b)
            continue
        # 标题不去重：同名标题重复出现是正常结构（如多张卡片的同名小标题）
        if b.kind is BlockKind.HEADING:
            out.append(b)
            recent.append(t)
            recent = recent[-window:]
            continue
        if t and t in recent:
            continue
        out.append(b)
        recent.append(t)
        recent = recent[-window:]
    for i, b in enumerate(out):
        b.order = i
    return out


def _drop_noise(blocks: list[Block]) -> list[Block]:
    """扔掉明显的噪音块。"""
    out: list[Block] = []
    for b in blocks:
        t = b.text.strip()
        if not t:
            continue
        if b.kind is BlockKind.PARAGRAPH and len(t) <= 2:
            continue
        # 纯符号 / 纯数字碎片
        if re.fullmatch(r"[\W\d_]+", t):
            continue
        # 常见 UI 文案
        if t in {"查看全部", "了解更多", "继续", "回到顶部", "首页", "上一页", "下一页"}:
            continue
        out.append(b)
    for i, b in enumerate(out):
        b.order = i
    return out


# ============================================================
# 对外入口
# ============================================================

def parse_html(
    html: str,
    source_url: str = "",
    doc_type: str = "other",
    category_id: str | None = None,
    site_section: str = "",
    min_chars: int = 300,
    preserve_content: bool = False,
) -> ParsedDoc:
    """HTML 字符串 → ParsedDoc。

    Set preserve_content for user-uploaded documents: retain visible body text,
    repeated/short fragments and content before headings. Website crawling keeps
    its evaluated default de-shelling behavior. Neither mode indexes scripts,
    styles, metadata or embedded media; original files remain separate evidence.
    """

    ex = _Extractor(preserve_content=preserve_content)
    try:
        ex.feed(html)
    except Exception:  # noqa: BLE001
        pass
    ex._flush()

    if preserve_content:
        blocks = ex.blocks
    else:
        blocks = _dedupe_repeated(ex.blocks)
        blocks = _cut_before_title(blocks)
        blocks = _dedupe_adjacent(blocks)
        blocks = _drop_noise(blocks)

    doc = ParsedDoc(
        source_url=source_url,
        title=ex.title,
        doc_type=doc_type,
        category_id=category_id,
        site_section=site_section,
        blocks=blocks,
    )
    doc.meta["usable"] = doc.is_usable(min_chars)
    return doc
