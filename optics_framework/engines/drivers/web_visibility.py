"""What a web page shows, for the drivers that ask the page: one rule, which the Chrome extension loads from the same file."""

from pathlib import Path

# The rule's functions, for a script that clips by them: the element lists' BOUNDS_JS and the popup guard.
VISIBILITY_RULE_JS = (Path(__file__).resolve().with_name("chrome_extension") / "visible-rects.js").read_text(encoding="utf-8")
# Per element [left, top, right, bottom] of what shows (with onScreen, the part the window shows now), or null.
VISIBLE_RECTS_JS = f"function (els, onScreen) {{\n{VISIBILITY_RULE_JS}\nreturn opticsVisibleRects(els, onScreen);\n}}"
VISIBLE_FLAGS_JS = f"(els, onScreen) => ({VISIBLE_RECTS_JS})(els, onScreen).map((part) => part !== null)"

# The text the document shows, one line per block. A page source cannot tell what a stylesheet, a closed <details> or an
# opacity of 0 hides. Inline markup adds no space, as on the screen, so 1<b>404</b> is one number; a button is a label of its
# own. A closed <select> shows its choice alone, and what a person typed is not the page's text.
SHOWN_TEXT_JS = r"""() => {
    const lines = [''];
    const add = (text) => { lines[lines.length - 1] += text; };
    const read = (parent, shows) => {
        const given = parent.assignedNodes ? parent.assignedNodes() : [];
        for (const node of Array.from(given.length ? given : (parent.shadowRoot || parent).childNodes)) {
            if (node.nodeType === Node.TEXT_NODE && shows) add(node.data);
            if (node.nodeType !== Node.ELEMENT_NODE) continue;
            const style = getComputedStyle(node);
            const boxless = style.display === 'contents';
            if (style.display === 'none' || (!boxless && style.opacity === '0')) continue;
            if (!boxless && node.checkVisibility && !node.checkVisibility()) continue;
            const visible = style.visibility === 'visible';
            const inline = boxless || (style.display.startsWith('inline') && !['BUTTON', 'SELECT'].includes(node.tagName));
            if (!inline) lines.push('');
            if (node.tagName === 'BR') add(' ');
            if (node.tagName === 'SELECT' && !node.multiple && node.size < 2) {
                if (visible) add(Array.from(node.selectedOptions, (option) => option.text).join(' '));
            } else if (node.tagName !== 'TEXTAREA') read(node, visible);
            if (!inline) lines.push('');
        }
    };
    if (document.documentElement) read(document, true);
    return lines.map((line) => line.replace(/\s+/g, ' ').trim()).filter(Boolean).join('\n');
}"""
