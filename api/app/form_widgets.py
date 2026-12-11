"""
Putting a value into one form field, whatever widget it is: a text box, a native <select>, a searchable
dropdown (react-select and other ARIA comboboxes, as on Greenhouse's job boards), a checkbox or radio group.

The fill agent used to drive searchable dropdowns itself: click, type, wait, click an option, check. That is
four or five model steps per dropdown, and a Greenhouse form can have twenty-five of them, so the agent ran
out of steps with the name and email still empty. Here one call fills a field and checks that it held.

Dropdowns are driven with the keyboard, not the mouse: focus the box, ArrowDown opens the menu, typing
filters it (and makes a type-ahead box such as a city search load its matches), ArrowDown moves to the
option and Enter picks it. Keys go to whatever has focus, so this works the same inside an iframe, where
mouse coordinates would be the iframe's, not the page's. Options are read from the dropdown's own
container: a page can keep hundreds of unrelated role=option elements around (a phone number's country list).
"""
import asyncio
import json
import re

# Field kinds DESCRIBE_JS reports.
TEXT, SELECT, COMBOBOX, CHECKBOX, RADIO, EDITABLE, FILE, OTHER = (
    "text", "select", "combobox", "checkbox", "radio", "editable", "file", "other")

# headFor(el, own): a field's question when no <label>, aria label or legend names it: the first heading (a legend,
# a label not wrapping one of its own controls, or anything with "label" in its class) in the nearest box around it
# that holds none of another question's controls. Lever puts the question in <div class="application-label"> and
# a <label> around each option, so every checkbox otherwise reads as its option ("English (ENG)", "Yes") and a text
# box as its input name ("cards[…][field0]"). `own` is the field's controls (a checkbox or radio group's members);
# a label naming one of them (Greenhouse's <label for="d1">Mathematics</label> beside its box) is an option, not the
# heading.
# Lever's "✱" required marker comes back as "*", which callers already strip.
QUESTION_HEAD_JS = r"""
  const headFor = (el, own) => {
    const owned = new Set(own);
    const words = n => (n && n.textContent || '').replace(/\s+/g, ' ').trim();
    const ctl = 'input:not([type=hidden]), select, textarea, [contenteditable=true]';
    let box = el.parentElement;
    for (let up = 0; box && up < 8; up++, box = box.parentElement) {
      if ([...box.querySelectorAll(ctl)].some(c => !owned.has(c))) return '';
      for (const head of box.querySelectorAll('legend, label, [class*=label], [class*=Label]')) {
        // An option's own label is no heading, whether it wraps its box (Lever) or names it with for= (Greenhouse).
        if ([...owned].some(c => head.contains(c) || (head.control && head.control === c))) continue;
        const t = words(head).replace(/✱/g, '*');
        if (t.replace(/\*/g, '').trim()) return t;
      }
    }
    return '';
  };
  // Ashby asks a yes or no with two buttons beside a hidden checkbox: which one is pressed shows only in aria-pressed.
  const pressOf = e => {
    const box = e.tagName === 'BUTTON' && e.hasAttribute('aria-pressed') || e.type === 'checkbox' ? e.parentElement : null;
    const buttons = box ? [...box.children].filter(c => c.tagName === 'BUTTON' && c.hasAttribute('aria-pressed')) : [];
    return buttons.length > 1 ? buttons : null;
  };
  const pressBoxes = e => [...e.parentElement.querySelectorAll('input')];
  const pressed = buttons => buttons.filter(b => b.getAttribute('aria-pressed') === 'true');
  // A label marked as required only by its class.
  const classRequired = node => !!node && /(^|[\s_-])required/i.test(node.className || '');
  // Ashby's checkbox groups: each box is named by its own option, under a fieldset whose question is a label with no
  // control, or, for a consent, only the first paragraph of a description.
  const checkSet = e => e.type === 'checkbox' && e.closest ? e.closest('fieldset[class*=checkbox-group]') : null;
  const setHead = set => {
    const words = n => (n && n.textContent || '').replace(/\s+/g, ' ').trim();
    const legend = words(set.querySelector('legend'));
    const title = [...set.querySelectorAll('[class*=question-title]')].map(words).find(Boolean);
    const told = set.querySelector('[class*=description] p') || set.querySelector('[class*=description]');
    return legend || title || words(told);
  };
  // Workable's checkbox and radio groups: the question is the aria-labelledby of a role=group or role=radiogroup
  // around the boxes, each box named by its own label (a checkbox group's boxes even have names of their own).
  const ariaSet = e => ['checkbox', 'radio'].includes(e.type) && e.closest
    ? e.closest('[role=group][aria-labelledby], [role=radiogroup][aria-labelledby]') : null;
  const ariaHead = set => (set.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean)
    .map(i => { const n = set.ownerDocument.getElementById(i); return (n && n.textContent || '').replace(/\s+/g, ' ').trim(); })
    .join(' ').trim();
  const boxesOf = (e, doc) => {
    const set = checkSet(e);
    if (set) return [...set.querySelectorAll('input[type=checkbox]')];
    const aria = ariaSet(e);
    if (aria) { const own = [...aria.querySelectorAll('input[type=' + e.type + ']')]; if (own.length > 1) return own; }
    return e.name ? [...doc.querySelectorAll('input[type=' + e.type + ']')].filter(m => m.name === e.name && !checkSet(m)) : [e];
  };
  // A lone box's own heading, when it has one beside its option ("Privacy Policy": "Acknowledge & Confirm").
  const loneHead = e => {
    if (!checkSet(e) && ariaSet(e)) return ariaHead(ariaSet(e));
    const set = checkSet(e) || e.closest('fieldset');
    return !set ? '' : checkSet(e) ? setHead(set) : (set.querySelector('legend') ? setHead(set) : '');
  };
  const pressRequired = e => {
    const entry = e.parentElement.parentElement;
    return !!entry && classRequired(entry.querySelector('label, legend, [class*=label], [class*=Label]'));
  };
"""

_DESCRIBE_JS = r"""function () {
  const el = this, doc = el.ownerDocument;
  const text = n => { if (!n) return ''; let t = n.textContent || '';
                      if (n.querySelectorAll) for (const g of n.querySelectorAll('svg, [role=listbox], [role=dialog], dialog')) if (g.textContent) t = t.replace(g.textContent, ' ');
                      return t.replace(/\s+/g, ' ').trim(); };
""" + QUESTION_HEAD_JS + r"""
  const labelOf = e => {
    if (e.labels && e.labels.length && text(e.labels[0])) return text(e.labels[0]);
    const ids = (e.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean);
    if (ids.length) return ids.map(i => text(doc.getElementById(i))).join(' ');
    if (e.getAttribute('aria-label')) return e.getAttribute('aria-label');
    const set = e.closest('fieldset');
    if (set && set.querySelector('legend')) return text(set.querySelector('legend'));
    return headFor(e, [e]) || e.getAttribute('placeholder') || '';
  };
  const tag = el.tagName.toLowerCase(), type = (el.getAttribute('type') || '').toLowerCase();
  let kind = 'other', options = [], group = '';
  const press = pressOf(el);
  if (press) { kind = 'radio'; options = press.map(text); group = headFor(el, pressBoxes(el)); }
  else if (tag === 'select') { kind = 'select'; options = [...el.options].map(o => text(o)).filter(Boolean); }
  else if (type === 'checkbox' || type === 'radio') {
    kind = type;
    const members = boxesOf(el, doc);
    options = members.length > 1 ? members.map(m => labelOf(m)) : [];
    const set = el.closest('fieldset');
    group = set && set.querySelector('legend') ? text(set.querySelector('legend')) : '';
    // Greenhouse and Lever: the group's question is the heading of the box around the checkboxes.
    if (!group && checkSet(el)) group = setHead(checkSet(el));
    if (!group && ariaSet(el) && members.length > 1) group = ariaHead(ariaSet(el));
    if (!group && members.length > 1) group = headFor(el, members);
  }
  else if (type === 'file') kind = 'file';
  else if (el.getAttribute('role') === 'combobox' || ['list', 'both'].includes(el.getAttribute('aria-autocomplete'))
           || /\bselect__input\b/.test(el.className) || el.closest('[class*=select__control]')) kind = 'combobox';
  else if (el.isContentEditable) kind = 'editable';
  else if (tag === 'textarea' || tag === 'input') kind = 'text';
  // What the form says with the field besides its label and options, e.g. the statement under Catapult's bare
  // "GDPR Statement": the text in the widest box around it that holds no other question's control.
  const controls = 'input:not([type=hidden]), select, textarea, [contenteditable=true]';
  const own = new Set(press ? pressBoxes(el) : kind === 'checkbox' || kind === 'radio' ? boxesOf(el, doc) : [el]);
  let block = el;
  while (block.parentElement && block.parentElement !== doc.body
         && [...block.parentElement.querySelectorAll(controls)].every(c => own.has(c))) block = block.parentElement;
  let details = '';
  if (block !== el) {
    const copy = block.cloneNode(true);
    copy.querySelectorAll('button[aria-pressed], label, legend, select, input, textarea, [class*=select__control], [class*=select__menu], ' +
                          'script, style, [aria-hidden=true]').forEach(n => n.remove());
    const parts = [], walk = doc.createTreeWalker(copy, NodeFilter.SHOW_TEXT);
    while (walk.nextNode()) parts.push(walk.currentNode.nodeValue);
    details = parts.join(' ').replace(/\s+/g, ' ').trim();
    // A question read from a heading (headFor) is in that box too: it's the label, not something said with it.
    const bare = s => s.replace(/[*✱]/g, ' ').replace(/\s+/g, ' ').trim();
    details = bare(details);
    for (const t of [group, labelOf(el)].map(bare).filter(Boolean)) details = details.split(t).join(' ');
    details = details.replace(/\s+/g, ' ').trim();
    if (!/[a-z]{3}/i.test(details)) details = '';
  }
  // Required when marked so, or when the label or the group's heading says so ("Degree *").
  const starred = t => /[*✱]\s*$/.test((t || '').trim());
  const required = [...own].some(c => c.required || c.getAttribute('aria-required') === 'true')
    || starred(group) || starred(labelOf(el)) || (press ? pressRequired(el) : classRequired(el.labels && el.labels[0]))
    || !!checkSet(el) && classRequired(checkSet(el).querySelector('[class*=question-title]'))
    || !!(el.closest('fieldset') && el.closest('fieldset').getAttribute('aria-required') === 'true');
  return JSON.stringify({kind, press: !!press, label: press ? group : labelOf(el), group, options, details: details.slice(0, 800), required,
    maxLength: el.maxLength > 0 ? el.maxLength : null,
    connected: el.isConnected,
    multi: !!(el.multiple ||
    (el.closest('[class*=select__container]') || el).querySelector?.('[class*=value-container--is-multi]'))});
}"""

# The options a combobox shows now: inside its own container (react-select), else in the listbox it names.
_OPTIONS_JS = r"""function () {
  const el = this, doc = el.ownerDocument;
  const text = n => { if (!n) return ''; let t = n.textContent || '';
                      if (n.querySelectorAll) for (const g of n.querySelectorAll('svg, [role=listbox], [role=dialog], dialog')) if (g.textContent) t = t.replace(g.textContent, ' ');
                      return t.replace(/\s+/g, ' ').trim(); };
  const box = el.closest('[class*=select__container]');
  let opts = box ? [...box.querySelectorAll('[class*=select__option], [role=option]')] : [];
  if (!opts.length) {
    const ids = [el.getAttribute('aria-controls'), el.getAttribute('aria-owns')].filter(Boolean).join(' ').split(/\s+/);
    for (const id of ids) { const list = id && doc.getElementById(id); if (list) opts = [...list.querySelectorAll('[role=option]')]; }
  }
  const focused = opts.find(o => o.getAttribute('data-active') === 'true' || o.querySelector('[data-active=true]'))
    || opts.find(o => /option--is-focused/.test(o.className) || o.getAttribute('aria-selected') === 'true'
                      || o.id && o.id === el.getAttribute('aria-activedescendant'));
  const shown = opts.map(text).filter(t => t && !/^no options$/i.test(t) && !/^loading/i.test(t));
  return JSON.stringify({options: shown, focused: focused ? text(focused) : null});
}"""

# What a field holds now, as the user would read it.
_HELD_JS = r"""function () {
  const el = this;
  const text = n => { if (!n) return ''; let t = n.textContent || '';
                      if (n.querySelectorAll) for (const g of n.querySelectorAll('svg, [role=listbox], [role=dialog], dialog')) if (g.textContent) t = t.replace(g.textContent, ' ');
                      return t.replace(/\s+/g, ' ').trim(); };
""" + QUESTION_HEAD_JS + r"""
  const press = pressOf(el);
  if (press) return JSON.stringify(pressed(press).map(text));
  const box = el.closest('[class*=select__container]');
  if (box) {
    const picked = [...box.querySelectorAll('[class*=single-value], [class*=multi-value__label]')].map(text);
    return JSON.stringify(picked);
  }
  if (el.tagName === 'SELECT') return JSON.stringify([...el.selectedOptions].map(text));
  if (el.isContentEditable) return JSON.stringify([el.innerText]);
  return JSON.stringify([el.value || '']);
}"""

_FOCUS_JS = "function () { this.scrollIntoView({block: 'center'}); this.focus(); }"

# Whether a dropdown left (blurred) is still open, and Escape may close it: never on Workable, where Escape closes
# the whole application.
_STILL_OPEN_JS = r"""function () {
  return this.getAttribute('aria-expanded') === 'true' && !/(^|\.)workable\.com$/i.test(this.ownerDocument.location.hostname);
}"""

_OPEN_JS = r"""function () { return this.getAttribute('aria-expanded') === 'true'; }"""

_MIDDLE_JS = r"""function () {
  this.scrollIntoView({block: 'nearest'});
  const r = this.getBoundingClientRect();
  return JSON.stringify(r.width && r.height ? {x: r.left + r.width / 2, y: r.top + r.height / 2} : null);
}"""

_SET_SELECT_JS = r"""function (wanted) {
  const opt = [...this.options].find(o => o.textContent.replace(/\s+/g, ' ').trim() === wanted);
  if (!opt) return false;
  this.value = opt.value;
  this.dispatchEvent(new Event('input', {bubbles: true}));
  this.dispatchEvent(new Event('change', {bubbles: true}));
  return true;
}"""

# Check exactly the group members named in `wanted` (a JSON list of labels), or set one box to `wanted`.
_SET_CHECKS_JS = r"""function (wanted, single) {
  const el = this, doc = el.ownerDocument;
  const text = n => { if (!n) return ''; let t = n.textContent || '';
                      if (n.querySelectorAll) for (const g of n.querySelectorAll('svg, [role=listbox], [role=dialog], dialog')) if (g.textContent) t = t.replace(g.textContent, ' ');
                      return t.replace(/\s+/g, ' ').trim(); };
  const labelOf = e => (e.labels && e.labels.length) ? text(e.labels[0]) : (e.getAttribute('aria-label') || '');
""" + QUESTION_HEAD_JS + r"""
  const press = pressOf(el);
  if (press) {
    for (const b of press) if (JSON.parse(wanted).includes(text(b)) && b.getAttribute('aria-pressed') !== 'true') b.click();
    return JSON.stringify(pressed(press).map(text));
  }
  const type = el.type;
  const members = boxesOf(el, doc);
  const want = JSON.parse(wanted);
  for (const m of members) {
    const on = single ? want === true : want.includes(labelOf(m));
    if (m.checked !== on && (on || type === 'checkbox')) m.click();
  }
  return JSON.stringify(members.filter(m => m.checked).map(labelOf));
}"""

# The labels of a checkbox or radio group's members checked now.
_CHECKED_JS = r"""function () {
  const el = this, doc = el.ownerDocument;
  const text = n => { if (!n) return ''; let t = n.textContent || '';
                      if (n.querySelectorAll) for (const g of n.querySelectorAll('svg, [role=listbox], [role=dialog], dialog')) if (g.textContent) t = t.replace(g.textContent, ' ');
                      return t.replace(/\s+/g, ' ').trim(); };
  const labelOf = e => (e.labels && e.labels.length) ? text(e.labels[0]) : (e.getAttribute('aria-label') || '');
""" + QUESTION_HEAD_JS + r"""
  return JSON.stringify(boxesOf(el, doc).filter(m => m.checked).map(labelOf));
}"""

_STOP = {"the", "of", "and", "a", "an", "in", "at", "for", "to", "or", "on"}
# What ticks or clears a single checkbox. A consent box is often answered in its own words: the user's saved
# "Consent" for Catapult's demographic-data box was refused as not yes or no.
_YES = re.compile(r"^(yes|y|true|checked|agree|i agree|accept|i accept|confirm|i confirm|consent|i consent|"
                  r"acknowledge|i acknowledge)\b", re.I)
_NO = re.compile(r"^(no|n|false|unchecked|disagree|do not|don['’]t|decline|i do not|i don['’]t)\b", re.I)


def _norm(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9+]+", str(text or "").lower()))


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", str(text or "").lower())) - _STOP


def best_option(value: str, options: list[str]) -> str | None:
    """The one option `value` names, or None when none or several could be it (answers.pick_option)."""
    if not options or not str(value or "").strip():
        return None
    from .answers import pick_option   # answers imports agent, which imports browser_agent: not at load time
    return pick_option(value, options)


def _queries(value: str) -> list[str]:
    """What to type into a searchable dropdown to find `value`: the value, then shorter forms of it."""
    value = " ".join(str(value).split())
    out = [value]
    plain = re.sub(r"^the\s+", "", value.split(",")[0], flags=re.I).strip()
    words = [w for w in plain.split() if w.lower() not in _STOP]
    # Lists often go by initials: "University of the West of England" is "Bristol, UWE".
    initials = "".join(w[0] for w in words).upper() if len(words) >= 3 else ""
    for q in (plain, " ".join(words[:3]), initials, words[0] if words else ""):
        if q and q not in out:
            out.append(q)
    return out


# A widget drawn as a checkbox (role=checkbox) over a real one it hides: the real one, which takes the click.
_BOX_INSIDE_JS = r"""function () {
  if (!this.matches || !this.matches('[role=checkbox], [role=radio]')) return null;
  const box = this.querySelector('input[type=checkbox], input[type=radio]')
              || (this.closest('label') && this.closest('label').querySelector('input[type=checkbox], input[type=radio]'));
  return box || null;
}"""

# Text read off the page (`text` in the scripts here) leaves out an icon's own words (Workable's info icon says "SVGs not
# supported by this browser.") and an open list or picker inside a label.

# A month picker (react-datepicker's, as on Workable): typing is ignored, a month is picked from a year's twelve.
# Opens it, then each call moves one year towards `year` or picks the month: "picked", "moved", or "none".
_PICK_MONTH_JS = r"""function (label, year) {
  const doc = this.ownerDocument;
  const seen = e => { const b = e.getBoundingClientRect(); return b.width > 0 || b.height > 0; };
  // Its own: in the box around it that holds no other field (Workable keeps two open, each beside its box).
  const own = () => { let box = this;
    while (box.parentElement && [...box.parentElement.querySelectorAll('input, select, textarea')].every(e => e === this)) {
      box = box.parentElement;
      const found = [...box.querySelectorAll('[role=listbox][aria-label^=month]')].filter(seen);
      if (found.length) return found[0]; }
    return null; };
  let list = own();
  if (!list) { this.focus(); this.click(); list = own(); }
  if (!list) return 'none';
  const option = [...list.querySelectorAll('[role=option]')].find(o => o.getAttribute('aria-label') === label);
  if (option) { option.click(); return 'picked'; }
  const shown = Number(((list.getAttribute('aria-label') || '').match(/\d{4}/) || [0])[0]);
  const box = list.closest('[role=dialog], dialog') || doc;
  const step = box.querySelector(shown > year ? '[aria-label="Previous Year"]' : '[aria-label="Next Year"]');
  if (!shown || shown === year || !step) return 'none';
  step.click();
  return 'moved';
}"""
_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December"]


def month_year(value: str) -> tuple[int, int] | None:
    """(month, year) for a value that is one month: "06/2021", "2021-06", "June 2021", "Jun 2021"; else None."""
    value = " ".join(str(value or "").split())
    m = re.fullmatch(r"(\d{1,2}) ?[/.-] ?(\d{4})", value)
    if m:
        month, year = int(m[1]), int(m[2])
    elif m := re.fullmatch(r"(\d{4}) ?[/.-] ?(\d{1,2})(?: ?[/.-] ?\d{1,2})?", value):
        month, year = int(m[2]), int(m[1])
    elif m := re.fullmatch(r"([A-Za-z]{3,9})\.?,? (\d{4})", value):
        names = [n for n in _MONTHS if n.lower().startswith(m[1].lower()) and (len(m[1]) == 3 or n.lower() == m[1].lower())]
        if len(names) != 1:
            return None
        month, year = _MONTHS.index(names[0]) + 1, int(m[2])
    else:
        return None
    return (month, year) if 1 <= month <= 12 and 1900 <= year <= 2100 else None


async def _pick_month(field: "Field", month: int, year: int) -> str | None:
    """Pick the month in the field's month picker; what the field then holds, or None if it isn't one."""
    label = f"Choose {_MONTHS[month - 1]} {year}"
    for _ in range(120):
        done = await field.call(_PICK_MONTH_JS, label, year)
        if done == "none":
            return None
        await asyncio.sleep(0.15)
        if done == "picked":
            return (await field.held() or [""])[0]
    return None


_KEYS = {"ArrowDown": ("ArrowDown", 40), "Enter": ("Enter", 13), "Escape": ("Escape", 27), "Backspace": ("Backspace", 8)}


class Field:
    """One element of the page, reached through the CDP session of the frame it lives in: from a browser-use
    node (`open()`), or from a JS object id already resolved in a session (find_by_label)."""

    def __init__(self, browser_session=None, node=None, *, send=None, session_id=None, object_id=None):
        self.browser_session, self.node = browser_session, node
        self.send, self.session_id, self.object_id = send, session_id, object_id

    async def open(self) -> "Field":
        if self.object_id:
            return self
        cdp = await self.browser_session.cdp_client_for_node(self.node)
        self.send, self.session_id = cdp.cdp_client.send, cdp.session_id
        resolved = await self.send.DOM.resolveNode(params={"backendNodeId": self.node.backend_node_id},
                                                   session_id=self.session_id)
        self.object_id = resolved["object"]["objectId"]
        inner = await self.send.Runtime.callFunctionOn(
            params={"objectId": self.object_id, "functionDeclaration": _BOX_INSIDE_JS, "returnByValue": False},
            session_id=self.session_id)
        if (inner.get("result") or {}).get("subtype") == "node":
            self.object_id = inner["result"]["objectId"]
        return self

    async def call(self, js: str, *args):
        result = await self.send.Runtime.callFunctionOn(
            params={"objectId": self.object_id, "functionDeclaration": js, "returnByValue": True,
                    "arguments": [{"value": a} for a in args]},
            session_id=self.session_id)
        return (result.get("result") or {}).get("value")

    async def key(self, name: str) -> None:
        key, code = _KEYS[name]
        for kind in ("keyDown", "keyUp"):
            await self.send.Input.dispatchKeyEvent(
                params={"type": kind, "key": key, "code": key, "windowsVirtualKeyCode": code}, session_id=self.session_id)
        await asyncio.sleep(0.05)

    async def close(self) -> None:
        """Close the field's open list by leaving the field; where that leaves it open (Workable's), by clicking the
        field itself; Escape only after both, and never on Workable (Escape closes its whole application)."""
        await self.call("function () { this.blur(); }")
        await asyncio.sleep(0.15)
        if await self.call(_OPEN_JS):
            await self.click()
            await asyncio.sleep(0.3)
        if await self.call(_STILL_OPEN_JS):
            await self.key("Escape")

    async def click(self) -> None:
        """A real mouse click in the middle of the field, as a person's: some lists open and shut only on one."""
        spot = json.loads(await self.call(_MIDDLE_JS))
        if not spot:
            return
        for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
            await self.send.Input.dispatchMouseEvent(
                params={"type": kind, "x": spot["x"], "y": spot["y"], "button": "left", "clickCount": 1},
                session_id=self.session_id)

    async def type(self, text: str) -> None:
        await self.send.Input.insertText(params={"text": text}, session_id=self.session_id)

    async def describe(self) -> dict:
        return json.loads(await self.call(_DESCRIBE_JS))

    async def held(self) -> list[str]:
        return json.loads(await self.call(_HELD_JS))

    async def shown(self) -> dict:
        return json.loads(await self.call(_OPTIONS_JS))

    async def clear_typed(self) -> None:
        """Remove text typed into a combobox's search box (react-select keeps it until blur)."""
        for _ in range(60):
            if not await self.call("function () { return this.value || ''; }"):
                return
            await self.key("Backspace")


async def read_options(field: Field) -> list[str]:
    """A dropdown's options: a <select>'s, a checkbox/radio group's labels, or what a combobox lists when opened
    ([] for a type-ahead box, which lists nothing until something is typed)."""
    info = await field.describe()
    if info["kind"] != COMBOBOX:
        return info["options"]
    await field.call(_FOCUS_JS)
    options: list[str] = []
    for _ in range(2):
        await asyncio.sleep(0.3)
        await field.key("ArrowDown")
        options = await _wait_options(field, 1.5)
        if options:
            break
    await field.close()
    if info.get("multi"):
        # A multi-select stops listing what's already picked: those are still its options.
        held = [h for h in await field.held() if h]
        options = held + [o for o in options if o not in held]
    return options


async def _wait_options(field: Field, seconds: float = 2.5) -> list[str]:
    options: list[str] = []
    for _ in range(int(seconds / 0.25)):
        await asyncio.sleep(0.25)
        latest = (await field.shown())["options"]
        if latest and latest == options:
            return latest          # settled
        options = latest
    return options


_FAR_DOWN = 10


async def _choose_in_combobox(field: Field, value: str) -> tuple[bool, str]:
    parts = [p.strip() for p in value.split(";") if p.strip()]
    if len(parts) > 1 and (await field.describe())["multi"]:
        # Several choices, as Windrush saves them: each picked in turn.
        picked = []
        for part in parts:
            ok, detail = await _choose_one(field, part)
            if not ok:
                return False, detail
            picked.append(detail)
        return True, "; ".join(picked)
    return await _choose_one(field, value)


async def _choose_one(field: Field, value: str) -> tuple[bool, str]:
    # Already picked (a multi-select no longer lists it): done.
    already = best_option(value, [h for h in await field.held() if h])
    if already and (await field.describe())["multi"]:
        return True, already
    if await field.call(_OPEN_JS):
        # Left open (the agent opened it to look): Workable picks nothing from a list it didn't open itself.
        await field.close()
    await field.call(_FOCUS_JS)
    await field.clear_typed()
    await field.key("ArrowDown")
    options = await _wait_options(field, 1.0)
    target = best_option(value, options)
    seen = list(options)
    if not target:
        for query in _queries(value):
            await field.clear_typed()
            await field.type(query)
            options = await _wait_options(field)
            seen = seen if not options else options
            target = best_option(value, options)
            if target:
                break
    elif options.index(target) > _FAR_DOWN:
        # Far down a long list ("Bristol, UWE" is 320th of 350): typing it narrows the list, instead of hundreds
        # of arrow presses. Back to the whole list if typing it doesn't find it.
        await field.clear_typed()
        await field.type(target)
        narrowed = await _wait_options(field)
        if target in narrowed:
            options = narrowed
        else:
            await field.clear_typed()
            await field.key("ArrowDown")
            options = await _wait_options(field, 1.0)
    if not target:
        await field.clear_typed()
        await field.close()
        listed = "; ".join(f"“{o}”" for o in seen[:15]) + (" …" if len(seen) > 15 else "")
        return False, (f"none of its options matches “{value}”" + (f". It lists: {listed}" if seen else
                                                                    ", and it listed nothing for it"))
    for _ in range(len(options) + 2):
        state = await field.shown()
        if state["focused"] == target:
            await field.key("Enter")
            break
        await field.key("ArrowDown")
    else:
        await field.close()
        return False, f"couldn't move to “{target}” in its list"
    await asyncio.sleep(0.3)
    held = await field.held()
    if (await field.describe())["multi"]:
        await field.close()
    # A dropdown can show less than the option it picked: a dial-code box shows "+44" for "United Kingdom +44".
    if any(h and (h == target or f" {_norm(h)} " in f" {_norm(target)} ") for h in held):
        return True, target
    return False, f"picked “{target}” but it shows {held or 'nothing'}"


async def fill(browser_session, node, value: str) -> tuple[bool, str]:
    """Put `value` into the field `node`, checked. Returns (True, what it now holds) or (False, why not)."""
    try:
        field = await Field(browser_session, node).open()
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"[:200]
    return await fill_field(field, value)


async def fill_field(field: Field, value: str) -> tuple[bool, str]:
    """fill() for a Field already opened."""
    try:
        info = await field.describe()
        kind = info["kind"]
        if not info.get("connected", True):
            return False, "that element is no longer on the page (the form re-rendered): use the current indexes"
        if info.get("maxLength") and len(value) > info["maxLength"] and kind in (TEXT, EDITABLE):
            return False, f"the box takes at most {info['maxLength']} characters and the value has {len(value)}"
        if kind == FILE:
            return False, "it's a file upload: use upload_file"
        if kind == COMBOBOX:
            return await _choose_in_combobox(field, value)
        if kind == SELECT:
            target = best_option(value, info["options"])
            if not target:
                return False, f"none of its options matches “{value}”. It lists: " + "; ".join(info["options"][:15])
            await field.call(_SET_SELECT_JS, target)
            held = await field.held()
            return (True, target) if target in held else (False, f"it shows {held} after choosing “{target}”")
        if kind in (CHECKBOX, RADIO):
            if info["options"]:   # a group: check the members the value names
                parts = [p.strip() for p in re.split(r"[;\n]|,(?![^(]*\))", value) if p.strip()]
                wanted = [best_option(p, info["options"]) for p in parts]
                if not parts or None in wanted:
                    return False, f"“{value}” isn't one of its choices: " + "; ".join(info["options"][:20])
                if info.get("press") and len(wanted) > 1:
                    return False, f"it takes one answer, and “{value}” is several"
                checked = json.loads(await field.call(_SET_CHECKS_JS, json.dumps(wanted), False))
                if not info.get("press") and not set(wanted) <= set(checked):
                    # Workable redraws a radio group a moment after the click, before it shows as checked.
                    await asyncio.sleep(0.4)
                    checked = json.loads(await field.call(_CHECKED_JS))
                if info.get("press"):
                    await asyncio.sleep(0.3)        # the page shows what's pressed once it has drawn again
                    checked = await field.held()
                    return (True, checked[0]) if checked == wanted else (False, f"it shows {checked or 'nothing'} pressed")
                ok = set(wanted) <= set(checked)
                return (True, ", ".join(checked)) if ok else (False, f"it shows {checked} checked")
            # Answered with its own words, as the form's one option ("Acme has my consent to contact me …"): ticked.
            own = _norm(value) and _norm(value) == _norm(info["label"])
            on = bool(own or _YES.search(value.strip()))
            if not on and not _NO.search(value.strip()):
                return False, f"a single checkbox takes yes or no, not “{value}”"
            checked = json.loads(await field.call(_SET_CHECKS_JS, json.dumps(on), True))
            return (True, "checked" if checked else "unchecked") if bool(checked) == on else (False, "it didn't change")
        if kind in (TEXT, EDITABLE):
            await field.call(_FOCUS_JS)
            await field.call("function () { if (typeof this.select === 'function') this.select(); else "
                             "document.getSelection().selectAllChildren(this); }")
            await field.type(value)
            held = (await field.held() or [""])[0]
            if " ".join(held.split()) == " ".join(value.split()):
                return True, value
            if same_amount(held, value):
                return True, held
            wanted = month_year(value)
            if wanted and month_year(held) != wanted:
                # Never Escape to close it: on Workable that closes the whole application.
                held = await _pick_month(field, *wanted) or held
            if wanted and month_year(held) == wanted:
                return True, held
            return False, f"it holds “{held[:80]}” instead"
        return False, "it isn't a field that takes a value"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"[:200]


# No leading zero: a phone number that lost its own isn't the same.
_AMOUNT = re.compile(r"([£$€]?) ?([1-9]\d{0,2}(?:,\d{3})+|[1-9]\d*)(\.\d{1,2})?")


def same_amount(held: str, value: str) -> bool:
    """Whether a box that keeps figures in its own way ("30,000", "30000.00") holds the amount put in ("£30,000").
    It may drop the currency sign, but not show another."""
    a, b = _AMOUNT.fullmatch(held.strip()), _AMOUNT.fullmatch(value.strip())
    return bool(a and b) and a[1] in ("", b[1]) \
        and float(a[2].replace(",", "") + (a[3] or "")) == float(b[2].replace(",", "") + (b[3] or ""))


def same_question(label: str, question: str) -> bool:
    """Whether a field's label is the question the model says it is: guards against an answer going into
    the field next to the one it belongs to."""
    from .answers import question_key
    a, b = question_key(label), question_key(question)
    if not a or not b:
        return False
    # As whole words: "Age" isn't in "What languages do you speak?", nor "City" in "Ethnicity".
    if f" {a} " in f" {b} " or f" {b} " in f" {a} ":
        return True
    wa, wb = _words(a), _words(b)
    return bool(wa and wb) and len(wa & wb) / min(len(wa), len(wb)) >= 0.7


# ── Finding a field by its label, and reading back what the form holds ──────────────────────────
# The fill agent names a field by an index from its last view of the page, which can be out of date (the page
# scrolled, or re-rendered) or made up. A question's label is what it reliably knows, so a field is also found
# by that: in the page and in any same-origin frame (a cross-origin frame's document can't be read from here).

_CONTROLS_JS = r"""
  const text = n => { if (!n) return ''; let t = n.textContent || '';
                      if (n.querySelectorAll) for (const g of n.querySelectorAll('svg, [role=listbox], [role=dialog], dialog')) if (g.textContent) t = t.replace(g.textContent, ' ');
                      return t.replace(/\s+/g, ' ').trim(); };
  const docs = [document];
  for (const f of document.querySelectorAll('iframe')) { try { if (f.contentDocument) docs.push(f.contentDocument); } catch (e) {} }
""" + QUESTION_HEAD_JS + r"""
  const labelOf = (e, doc) => {
    if (e.labels && e.labels.length && text(e.labels[0])) return text(e.labels[0]);
    const ids = (e.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean);
    if (ids.length) return ids.map(i => text(doc.getElementById(i))).join(' ');
    if (e.getAttribute('aria-label')) return e.getAttribute('aria-label');
    if (pressOf(e)) return headFor(e, pressBoxes(e));
    // A checkbox or radio without its own label is named by its group (groupOf); anything else by its heading.
    return ['checkbox', 'radio'].includes(e.type) ? '' : headFor(e, [e]);
  };
  const groupOf = (e, doc) => {
    const type = e.type;
    const members = boxesOf(e, doc);
    if (members.length < 2) return null;
    if (checkSet(e)) return {label: setHead(checkSet(e)), members};
    const set = e.closest('fieldset');
    if (set && set.querySelector('legend')) return {label: text(set.querySelector('legend')), members};
    if (ariaSet(e)) return {label: ariaHead(ariaSet(e)), members};
    return {label: headFor(e, members), members};
  };
  const shown = el => { const s = el.ownerDocument.defaultView.getComputedStyle(el); const b = el.getBoundingClientRect();
                        return s.display !== 'none' && s.visibility !== 'hidden' && (b.width > 0 || b.height > 0); };
  // Out of sight, unless it's a box hidden from screen readers only because its own widget draws it and is read out
  // instead (Workable's "I currently work here": the input inside its label, beside a role=checkbox).
  const unseen = el => !!el.closest('[aria-hidden=true]')
    && !(['checkbox', 'radio'].includes(el.type) && el.getAttribute('aria-hidden') === 'true'
         && !(el.parentElement && el.parentElement.closest('[aria-hidden=true]')) && !!el.closest('label, [role=checkbox], [role=radio]'));
  // Never a password box: what's typed there must not leave the browser.
  const controls = 'input:not([type=hidden]):not([type=file]):not([type=submit]):not([type=button]):not([type=password]), select, textarea, [contenteditable=true]';
"""

# labelled(wanted): the fields labelled `wanted` exactly, and those whose label holds it or is held by it.
_LABELLED_JS = r"""
  const key = s => s.toLowerCase().replace(/\((required|optional)\)|\*/g, ' ').replace(/[^a-z0-9]+/g, ' ').trim();
  const labelled = wanted => {
    const w = key(wanted), exact = [], close = [];
    if (!w) return {exact, close};
    for (const doc of docs) for (const el of doc.querySelectorAll(controls)) {
      if (unseen(el)) continue;
      const isBox = el.type === 'checkbox' || el.type === 'radio';
      const group = isBox ? groupOf(el, doc) : null;
      if (group && group.members[0] !== el) continue;
      const lone = isBox && !group && !pressOf(el) ? loneHead(el) : '';
      const names = [group ? group.label : labelOf(el, doc), lone].map(key).filter(Boolean);
      if (names.includes(w)) exact.push(el);
      else if (names.some(k => Math.min(k.length, w.length) >= 12 && (k.includes(w) || w.includes(k)))) close.push(el);
    }
    return {exact, close};
  };"""

_FIND_JS = "(wanted) => {" + _CONTROLS_JS + _LABELLED_JS + r"""
  const {exact, close} = labelled(wanted);
  return exact.length === 1 ? exact[0] : (!exact.length && close.length === 1 ? close[0] : null);
}"""

_COUNT_JS = "(wanted) => {" + _CONTROLS_JS + _LABELLED_JS + r"""
  return labelled(wanted).exact.length;
}"""

_FIND_NTH_JS = "(wanted, n) => {" + _CONTROLS_JS + _LABELLED_JS + r"""
  return labelled(wanted).exact[n] || null;
}"""

# Every field that holds something, as {label, value}: what the user would read on the form.
_FILLED_JS = "() => {" + _CONTROLS_JS + r"""
  const out = [], seen = new Set();
  for (const doc of docs) for (const el of doc.querySelectorAll(controls)) {
    if (unseen(el) || el.disabled) continue;
    const box = el.closest('[class*=select__container]');
    if (box) {
      const picked = [...box.querySelectorAll('[class*=single-value], [class*=multi-value__label]')].map(text).filter(Boolean);
      if (picked.length) out.push({label: labelOf(el, doc), value: picked.join(', ')});
      continue;
    }
    const press = pressOf(el);
    if (press) {
      const on = pressed(press).map(text);
      if (on.length) out.push({label: labelOf(el, doc), value: on.join(', ')});
      continue;
    }
    if (!shown(el)) continue;
    if (el.type === 'checkbox' || el.type === 'radio') {
      const group = groupOf(el, doc);
      if (group) {
        if (seen.has(group.members[0])) continue;
        seen.add(group.members[0]);
        const on = group.members.filter(m => m.checked).map(m => labelOf(m, doc));
        if (on.length) out.push({label: group.label, value: on.join(', ')});
      } else if (el.checked) {
        // A lone box under its own heading ("Privacy Policy": "Acknowledge & Confirm") is that heading's answer.
        const head = loneHead(el), own = labelOf(el, doc);
        if (head && own && head !== own) out.push({label: head, value: own, ticked: true});
        else out.push({label: own || head, value: 'checked'});
      }
      continue;
    }
    const value = el.tagName === 'SELECT' ? [...el.selectedOptions].map(text).join(', ')
                : el.isContentEditable ? el.innerText.trim() : String(el.value || '').trim();
    if (value && !(el.tagName === 'SELECT' && el.selectedIndex === 0 && !el.value)) out.push({label: labelOf(el, doc), value});
  }
  return JSON.stringify(out);
}"""


async def _tab(browser_session):
    cdp = await browser_session.get_or_create_cdp_session(focus=False)
    return cdp.cdp_client.send, cdp.session_id


async def find_by_label(browser_session, label: str) -> Field | None:
    """The one field on the page whose label is `label` (a checkbox group's first box), or None."""
    send, session_id = await _tab(browser_session)
    result = await send.Runtime.evaluate(
        params={"expression": f"({_FIND_JS})({json.dumps(str(label))})", "returnByValue": False},
        session_id=session_id)
    found = result.get("result") or {}
    if found.get("subtype") != "node" or not found.get("objectId"):
        return None
    return Field(send=send, session_id=session_id, object_id=found["objectId"])


async def labelled_fields(browser_session, label: str) -> list[Field]:
    """Every field labelled `label` exactly, in page order: both of a Greenhouse form's "Country" fields."""
    send, session_id = await _tab(browser_session)
    fields = []
    for n in range(await label_count(browser_session, label)):
        result = await send.Runtime.evaluate(
            params={"expression": f"({_FIND_NTH_JS})({json.dumps(str(label))}, {n})", "returnByValue": False},
            session_id=session_id)
        found = result.get("result") or {}
        if found.get("subtype") == "node" and found.get("objectId"):
            fields.append(Field(send=send, session_id=session_id, object_id=found["objectId"]))
    return fields


async def label_count(browser_session, label: str) -> int:
    """How many fields on the page are labelled `label`: a Greenhouse form can have two "Country" fields, the
    phone's dial-code box and the address's country."""
    try:
        send, session_id = await _tab(browser_session)
        result = await send.Runtime.evaluate(
            params={"expression": f"({_COUNT_JS})({json.dumps(str(label))})", "returnByValue": True},
            session_id=session_id)
        return int((result.get("result") or {}).get("value") or 0)
    except Exception:
        return 0


async def filled_fields(browser_session) -> list[dict] | None:
    """[{label, value}] for every field on the page that holds something; None if the page can't be read."""
    try:
        send, session_id = await _tab(browser_session)
        result = await send.Runtime.evaluate(params={"expression": f"({_FILLED_JS})()", "returnByValue": True},
                                             session_id=session_id)
        found = json.loads(result["result"]["value"])
    except Exception:
        return None
    return [{"label": str(f.get("label") or "")[:200], "value": str(f.get("value") or "")[:300],
             **({"ticked": True} if f.get("ticked") else {})}
            for f in found if isinstance(f, dict)]


async def page_text(browser_session) -> str:
    """What the page shows as text, its same-origin frames included; '' if it can't be read."""
    script = """() => { let t = document.body ? document.body.innerText : '';
      for (const f of document.querySelectorAll('iframe')) { try { t += '\\n' + f.contentDocument.body.innerText; } catch (e) {} }
      return t.slice(0, 60000); }"""
    try:
        send, session_id = await _tab(browser_session)
        result = await send.Runtime.evaluate(params={"expression": f"({script})()", "returnByValue": True}, session_id=session_id)
        return str(result["result"]["value"])
    except Exception:
        return ""
