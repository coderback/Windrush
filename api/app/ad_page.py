"""
The job ad in a careers page that has no JSON-LD: read from its microdata (SmartRecruiters), from Adzuna's own ad
section, or else from the one block of the page that is plainly a job ad.

The last is deliberately strict, because what it returns is scored and written to: menus, forms and footers are left
out, the block has to be long enough, mostly not links, and use several of the things an ad says. A page that isn't
clearly an ad, or says the job has closed, gives "".
"""
import re
from html.parser import HTMLParser

_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
_SKIP = {"script", "style", "noscript", "template", "svg", "nav", "header", "footer", "form", "aside", "dialog", "select",
         "button", "iframe", "head"}
# Parts of a page by what their class or id says they are. Never the page's own frame: a body can be "modal-open".
_SKIP_NAMES = {"nav", "navbar", "navigation", "menu", "footer", "cookie", "cookies", "modal", "cart", "breadcrumb",
               "breadcrumbs", "newsletter", "sidebar", "related", "similar", "chatbot"}
_FRAME = {"html", "body", "main", "article"}
_BLOCK = {"p", "div", "li", "ul", "ol", "tr", "table", "section", "article", "main", "h1", "h2", "h3", "h4", "h5", "h6",
          "dl", "dt", "dd", "blockquote", "pre"}

_LISTS = {"div", "ul", "ol", "section", "table", "dl"}

_MIN_AD, _MAX_LINKED, _MIN_CUES = 600, 0.35, 5
# What an ad says. The first group is about the work itself, and at least one of it has to be there.
_WORK = [re.compile(p, re.I) for p in (
    r"\bresponsibilit", r"\b(?:requirements|qualifications)\b", r"\byou(?:['’]ll| will)\b", r"\b(?:the|this|your) role\b",
    r"\blooking for\b")]
_CUES = [*_WORK, *(re.compile(p, re.I) for p in (
    r"\bexperience\b", r"\bskills\b", r"\b(?:salary|benefits|pension|annual leave)\b", r"\b(?:degree|graduates?)\b",
    r"\bapply\b", r"\bteam\b"))]
_CLOSED = re.compile(r"\b(?:job|position|role|vacancy|posting|advert)\b[^.\n]{0,40}\b(?:no longer (?:available|open|accepting)|"
                     r"has (?:now )?(?:closed|expired|been filled))|page not found", re.I)


class _Node:
    __slots__ = ("tag", "attrs", "children", "chars", "linked", "links")

    def __init__(self, tag: str, attrs: dict):
        self.tag, self.attrs, self.children = tag, attrs, []
        self.chars = self.linked = self.links = 0


class _Tree(HTMLParser):
    def __init__(self):
        super().__init__()
        self.root = _Node("", {})
        self.open = [self.root]

    def handle_starttag(self, tag, attrs):
        if tag == "br":
            self.open[-1].children.append("\n")
        if tag in _VOID:
            return
        if tag in ("li", "p") and self.open[-1].tag == tag:     # left open, as HTML allows
            self.open.pop()
        node = _Node(tag, {k: v or "" for k, v in attrs})
        self.open[-1].children.append(node)
        self.open.append(node)

    def handle_endtag(self, tag):
        for i in range(len(self.open) - 1, 0, -1):
            if self.open[i].tag == tag:
                del self.open[i:]
                return

    def handle_data(self, data):
        self.open[-1].children.append(data)


def _skipped(node: _Node) -> bool:
    if node.tag in _SKIP:
        return True
    if node.tag in _FRAME or not node.tag:
        return False
    names = re.split(r"[\s_-]+", f"{node.attrs.get('class', '')} {node.attrs.get('id', '')}".lower())
    return bool(_SKIP_NAMES.intersection(names)) or node.attrs.get("aria-hidden") == "true"


def _measure(node: _Node, in_link: bool = False) -> None:
    """Drop the parts that aren't the page's content and count what is left: characters, those inside links, and links."""
    in_link = in_link or node.tag == "a"
    kept = []
    for child in node.children:
        if isinstance(child, str):
            n = len(" ".join(child.split()))
            node.chars += n
            node.linked += n if in_link else 0
        elif _skipped(child):
            continue
        else:
            _measure(child, in_link)
            if child.tag in _LISTS and child.links >= 4 and child.linked > 0.6 * child.chars:
                continue        # a menu, or a list of other jobs, whatever the page calls it
            node.links += child.links + (child.tag == "a")
            node.chars += child.chars
            node.linked += child.linked
        kept.append(child)
    node.children = kept


def _raw_text(node: _Node, out: list[str]) -> None:
    if node.tag == "li":
        out.append("\n- ")
    for child in node.children:
        if isinstance(child, str):
            out.append(child if child == "\n" else re.sub(r"\s+", " ", child))
        elif child.tag not in ("script", "style"):
            _raw_text(child, out)
    if node.tag in _BLOCK:
        out.append("\n")


def _text(*nodes: _Node) -> str:
    out: list[str] = []
    for node in nodes:
        _raw_text(node, out)
        out.append("\n")
    text = re.sub(r"[ \t\xa0]+", " ", "".join(out))
    text = re.sub(r" ?\n ?", "\n", text)
    text = re.sub(r"\n- \n+", "\n- ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _find(node: _Node, wanted) -> list[_Node]:
    """The outermost nodes `wanted` accepts, in the page's order."""
    if node.tag and wanted(node):
        return [node]
    return [hit for child in node.children if isinstance(child, _Node) for hit in _find(child, wanted)]


def _microdata(root: _Node) -> str:
    posting = _find(root, lambda n: "schema.org/jobposting" in n.attrs.get("itemtype", "").lower())
    parts = {"description", "responsibilities", "qualifications", "skills", "incentivecompensation"}
    return _text(*(hit for p in posting[:1] for hit in _find(p, lambda n: n.attrs.get("itemprop", "").lower() in parts)))


def _the_ad(root: _Node) -> str:
    _measure(root)
    node = root
    while True:     # into the part that holds nearly all of the page's words
        inside = next((c for c in node.children if isinstance(c, _Node) and c.chars >= 0.85 * node.chars), None)
        if inside is None or not node.chars:
            break
        node = inside
    if node.chars < _MIN_AD or node.linked > _MAX_LINKED * node.chars:
        return ""
    text = _text(node)
    if _CLOSED.search(text) or not any(c.search(text) for c in _WORK) or sum(bool(c.search(text)) for c in _CUES) < _MIN_CUES:
        return ""
    return text


def ad_text(raw_html: str) -> str:
    """The job ad's text in this page, or "" when the page isn't clearly one."""
    if not raw_html:
        return ""
    tree = _Tree()
    try:
        tree.feed(raw_html)
        tree.close()
        found = _microdata(tree.root)
        if len(found) >= 200:
            return found
        adzuna = _find(tree.root, lambda n: n.tag == "section" and "adp-body" in n.attrs.get("class", "").split())
        return _text(adzuna[0]) if adzuna else _the_ad(tree.root)
    except RecursionError:      # nested past any real page
        return ""
