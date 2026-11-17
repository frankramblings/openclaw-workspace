// Minimal, self-contained Markdown → HTML for chat messages.
//
// Safety model: escape-first. Every piece of source text is HTML-escaped before
// any markdown transform runs, so message content can never inject HTML. Markdown
// tokens (`**`, `*`, `` ` ``, `[](…)`, `#`, `-`…) are ASCII and survive escaping.
// Links are restricted to http(s)/mailto/relative; anything else is defused.
//
// Scope is the common chat subset — headings, bold/italic/strike, inline code,
// fenced code, links, ordered/unordered lists, blockquotes, hr, GFM pipe tables,
// paragraphs with soft line breaks. Nested lists are intentionally out of scope.
import { esc } from './dom.js';

// Sentinels that protect inline-code spans from markdown/escaping. NUL never
// appears in chat text and esc() leaves it untouched, so it round-trips safely.
const C0 = '\u0000';
const C1 = '\u0001';
const C2 = '';
const C3 = '';

function safeUrl(url) {
  return /^(https?:|mailto:|\/|#)/i.test(String(url || '').trim()) ? url : '#';
}

function isVaultPath(url) {
  const s = String(url || '').trim();
  if (/^(https?:|mailto:|#)/i.test(s)) return false;
  return /^~\/\.openclaw\/workspace\//.test(s)
    || s.includes('/.openclaw/workspace/')
    || isFilePath(s);
}

export function workspacePath(url) {
  const s = String(url || '').trim();
  const tilde = '~/.openclaw/workspace/';
  const marker = '/.openclaw/workspace/';
  if (s.startsWith(tilde)) return { path: s.slice(tilde.length), root: 'workspace' };
  const i = s.indexOf(marker);
  if (i >= 0) return { path: s.slice(i + marker.length), root: 'workspace' };
  // ~/… paths outside the vault (e.g. ~/.openclaw/skill-workshop/…, ~/meetings/…,
  // ~/.claude/…) go through the `home` root allowlist in workspace_files.py.
  if (s.startsWith('~/')) return { path: s.slice(2), root: 'home' };
  return { path: s, root: 'workspace' };
}

// data-act/arg/root for a file mention. `~/…` paths get the `home` root here
// too (not only in [label](~/…) links), else a backticked `~/x.md` opened as a
// workspace-relative path and silently failed.
function fileAttrs(raw) {
  const { path, root } = workspacePath(raw);
  const rootAttr = root === 'workspace' ? '' : ` data-root="${esc(root)}"`;
  return `data-act="wsOpenFile" data-arg="${esc(path)}"${rootAttr}`;
}

function link(text, url) {
  if (isVaultPath(url)) {
    return `<span class="file-link" ${fileAttrs(url)}>${text}</span>`;
  }
  // `url` is already HTML-escaped by inline() (escape-first), so it goes into
  // the attribute as-is; escaping again turned `&` into `&amp;amp;` and broke
  // every link with a query string.
  return `<a href="${safeUrl(url)}" target="_blank" rel="noopener noreferrer">${text}</a>`;
}

// Bare-URL autolinking. Models write URLs as plain text (often with a :port or
// a trailing period), and a chat that leaves them dead forces copy/paste. Bare
// http(s) URLs are lifted into sentinels BEFORE emphasis/path processing so
// `_`/`*` inside a URL (`__openclaw__`, `wfnk_SAMPLE_x`) can't become <em>, and
// the path linker can't hijack `8011/jingles/a.mp3` out of the middle of one.
// The text is already HTML-escaped when this runs, so the regex stops at the
// escaped forms of the characters that must end a URL (" ' < >).
const C4 = '\u0004';
const C5 = '\u0005';
// Not preceded by `](` (the target of a markdown link, handled by link()).
const URL_RE = /(?<!\]\()https?:\/\/(?:(?!&(?:quot|#39|lt|gt);)[^\s\u0000-\u0005])+/gi;

// Split trailing sentence punctuation / unbalanced closers off a matched URL.
function splitUrlTail(raw) {
  let url = raw;
  let tail = '';
  for (;;) {
    const ent = url.match(/&(?:quot|#39|lt|gt);$/);
    if (ent) { tail = ent[0] + tail; url = url.slice(0, -ent[0].length); continue; }
    const last = url.slice(-1);
    if (/[.,;:!?*~]/.test(last)) { tail = last + tail; url = url.slice(0, -1); continue; }
    if (last === ')' && (url.match(/\(/g) || []).length < (url.match(/\)/g) || []).length) {
      tail = last + tail; url = url.slice(0, -1); continue;
    }
    return [url, tail];
  }
}

function extractUrls(s, urls) {
  return s.replace(URL_RE, (raw) => {
    const [url, tail] = splitUrlTail(raw);
    if (!/^https?:\/\/[^/?#]/i.test(url)) return raw; // scheme with no host
    urls.push(url);
    return C4 + (urls.length - 1) + C5 + tail;
  });
}

// Same tag-aware inAnchor scan as linkifyPaths: a URL that sits inside a
// markdown link's label stays plain text there (one click target, not two).
function restoreUrls(html, urls) {
  let inAnchor = false;
  const SENTINEL_RE = new RegExp(C4 + '(\\d+)' + C5, 'g');
  return html.replace(/(<[^>]+>)|([^<]+)/g, (m, tag, text) => {
    if (tag) {
      if (/^<a[\s>]/i.test(tag)) inAnchor = true;
      else if (/^<\/a>/i.test(tag)) inAnchor = false;
      return tag;
    }
    return text.replace(SENTINEL_RE, (_, i) => {
      const url = urls[+i];
      return inAnchor
        ? url
        : `<a href="${url}" target="_blank" rel="noopener noreferrer" class="auto-link">${url}</a>`;
    });
  });
}

// Known text-file extensions whose bare filenames are worth linking (used for
// code spans; plain-text matching requires a slash to reduce false positives).
const FILE_EXTS = /^(md|txt|json|js|mjs|ts|tsx|jsx|py|css|html|htm|sh|yaml|yml|toml|ini|csv|log|sql|env|skill|rb|go|rs|c|cpp|h|java|kt|swift|vue|svelte|php)$/i;

function isFilePath(s) {
  if (!s || /[\s'"<>]/.test(s)) return false;
  if (s.includes('/')) return /\w/.test(s);
  const dot = s.lastIndexOf('.');
  return dot > 0 && FILE_EXTS.test(s.slice(dot + 1));
}

// Turn path-like tokens in HTML text nodes into clickable spans. Splits on HTML
// tags so we never mangle attribute values or tag names. Only matches paths
// with a slash — bare filenames in plain text have too many false positives.
// Text already inside an <a>...</a> (a markdown link whose display text itself
// looks like a path, e.g. `[foo/bar.txt](https://example.com)`) is left alone
// — wrapping it in a second, nested wsOpenFile span put two click targets on
// one run of text: the outer <a> navigates, the inner span opens the
// workspace file (which usually isn't even what that link points at), and
// which one a click actually fires became ambiguous (nested interactive
// elements, nothing to do with here being an <a>).
function linkifyPaths(html) {
  const PATH_RE = /(?<![.\w/\\])((?:\.{1,2}\/|\/)?(?:[\w.-]+\/)+[\w.-]+\.[\w]{1,10})(?![.\w/])/g;
  let inAnchor = false;
  return html.replace(/(<[^>]+>)|([^<]+)/g, (m, tag, text) => {
    if (tag) {
      if (/^<a[\s>]/i.test(tag)) inAnchor = true;
      else if (/^<\/a>/i.test(tag)) inAnchor = false;
      return tag;
    }
    if (inAnchor) return text;
    return text.replace(PATH_RE, (path) =>
      `<span class="file-link" ${fileAttrs(path)}>${path}</span>`
    );
  });
}

// Restore the C0/C1 code-span sentinels into real <code> elements, same
// tag-aware inAnchor scan as linkifyPaths above. Runs AFTER linkifyPaths (a
// markdown link's label — `[`src/app.py`](url)` — still holds its code
// span as an unresolved sentinel at that point, since code spans are pulled
// out before the `[]()` substitution even runs), so this needs its OWN
// anchor guard: a code span that resolves to a clickable file-link inside an
// <a> would nest a second, conflicting data-act click target under the
// link's — the exact "two click targets on one run of text" problem
// linkifyPaths already solves for plain-text paths.
function restoreCodeSpans(html, codes) {
  let inAnchor = false;
  const SENTINEL_RE = new RegExp(C0 + '(\\d+)' + C1, 'g');
  return html.replace(/(<[^>]+>)|([^<]+)/g, (m, tag, text) => {
    if (tag) {
      if (/^<a[\s>]/i.test(tag)) inAnchor = true;
      else if (/^<\/a>/i.test(tag)) inAnchor = false;
      return tag;
    }
    return text.replace(SENTINEL_RE, (_, i) => {
      const raw = codes[+i];
      const escaped = esc(raw);
      if (!inAnchor && isFilePath(raw.trim())) {
        return `<code class="code-inline file-link" ${fileAttrs(raw.trim())}>${escaped}</code>`;
      }
      return `<code class="code-inline">${escaped}</code>`;
    });
  });
}

// Restore inline-math sentinels into <span class="math-inline"> placeholders.
// No inAnchor tag-scan needed (unlike restoreCodeSpans/linkifyPaths) — math
// spans aren't clickable, so there's no nested-click-target concern.
function restoreMathSpans(html, maths) {
  const SENTINEL_RE = new RegExp(C2 + '(\\d+)' + C3, 'g');
  return html.replace(SENTINEL_RE, (_, i) => {
    const escaped = esc(maths[+i]);
    return `<span class="math-inline" data-math="${escaped}">${escaped}</span>`;
  });
}

// Inline formatting on a single run of raw text. Code spans are pulled out and
// escaped separately so their contents are never treated as markdown.
export function inline(text) {
  const codes = [];
  let s = String(text == null ? '' : text).replace(/`([^`]+)`/g, (_, c) => {
    codes.push(c);
    return C0 + (codes.length - 1) + C1;
  });
  const maths = [];
  s = s.replace(/\\\(([\s\S]+?)\\\)/g, (_, m) => {
    maths.push(m);
    return C2 + (maths.length - 1) + C3;
  });
  s = esc(s); // escape &<>"' on everything that isn't a protected code/math span
  const urls = [];
  s = extractUrls(s, urls);
  s = s
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/__([^_]+)__/g, '<strong>$1</strong>')
    .replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>')
    .replace(/(^|[^_\w])_([^_\n]+)_(?=[^_\w]|$)/g, '$1<em>$2</em>')
    .replace(/~~([^~]+)~~/g, '<del>$1</del>')
    .replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, t, u) => link(t, u));
  s = restoreUrls(s, urls);
  s = linkifyPaths(s);
  s = restoreCodeSpans(s, codes);
  return restoreMathSpans(s, maths);
}

// Inline image sharing (parity with desktop markdown.js _extractSharedImages).
// The agent shares an existing file with `MEDIA:<path>` on its own line; it may
// also paste a raw `<img src="data:image/…">` or `![alt](data:image/…)`. These
// aren't markdown, so we lift them out before line parsing and emit real <img>s
// (local paths served by the allow-listed /api/workspace-media route).
function sharedImageHtml(src) {
  const e = esc(src);
  // data-act="imgView" → tapping opens the fullscreen viewer (see app.js).
  return `<div class="shared-image" data-act="imgView" data-arg="${e}">`
    + `<img src="${e}" alt="shared image" loading="lazy"></div>`;
}

function extractSharedImages(text) {
  let imagesHtml = '';
  text = text.replace(/<img\b[^>]*?\bsrc\s*=\s*["'](data:image\/[^"']+)["'][^>]*>/gi,
    (_m, src) => { imagesHtml += sharedImageHtml(src); return ''; });
  text = text.replace(/!\[[^\]]*\]\((data:image\/[^)\s]+)\)/gi,
    (_m, src) => { imagesHtml += sharedImageHtml(src); return ''; });
  text = text.replace(/^[ \t>*-]*MEDIA:\s*`?\s*([^\n`]+?)\s*`?[ \t]*$/gim, (_m, raw) => {
    const p = raw.trim();
    if (!p) return '';
    // http(s), data:, and same-origin URLs (`/api/…`, `/__openclaw__/…`) pass
    // through as-is. Everything else (bare filesystem paths like `/srv/...`
    // or `~/…`) goes through the allow-listed workspace-media proxy. Without
    // the `/api/` / `/__openclaw__/` carve-out, managed-outgoing image URLs
    // rehydrated by `_map_history` on refresh got wrapped as file paths and
    // 404'd.
    const isDirectUrl = /^(https?:|data:image\/|\/(api|__openclaw__)\/)/i.test(p);
    const src = isDirectUrl ? p : '/api/workspace-media?path=' + encodeURIComponent(p);
    imagesHtml += sharedImageHtml(src);
    return '';
  });
  return { text: text.replace(/\n{3,}/g, '\n\n').trim(), imagesHtml };
}

const RE = {
  fence: /^```/,
  heading: /^(#{1,6})\s+(.*)$/,
  hr: /^\s*([-*_])\1\1+\s*$/,
  quote: /^\s*>\s?/,
  ul: /^\s*[-*+]\s+/,
  ol: /^\s*(\d+)[.)]\s+/,
  blank: /^\s*$/,
  mathDelim: /^\s*(\$\$|\\\[|\\\])\s*$/,
  mathOneLine: /^\s*(?:\$\$(.+)\$\$|\\\[(.+)\\\])\s*$/,
};

function startsBlock(line) {
  return RE.fence.test(line) || RE.heading.test(line) || RE.hr.test(line)
    || RE.quote.test(line) || RE.ul.test(line) || RE.ol.test(line)
    || RE.mathDelim.test(line) || RE.mathOneLine.test(line);
}

// --- GFM pipe tables --------------------------------------------------------
// A table is a header row containing a pipe, immediately followed by a
// delimiter row of dashes (with optional : alignment markers), e.g.
//   | A | B |
//   |:--|--:|
//   | 1 | 2 |
// The delimiter row is what disambiguates a real table from prose that merely
// contains a "|", so a header alone never triggers table parsing.
const RE_TABLE_SEP = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/;

function isTableSep(line) {
  return line != null && line.includes('-') && RE_TABLE_SEP.test(line);
}

function isTableStart(lines, i) {
  const head = lines[i];
  return head != null && head.includes('|') && /\S/.test(head)
    && isTableSep(lines[i + 1]);
}

// Split one table row into trimmed cells, honoring \| escapes and ignoring the
// optional leading/trailing pipes.
function splitTableRow(row) {
  let s = row.trim();
  if (s.startsWith('|')) s = s.slice(1);
  if (s.endsWith('|')) s = s.slice(0, -1);
  const cells = [];
  let cur = '';
  for (let k = 0; k < s.length; k++) {
    if (s[k] === '\\' && s[k + 1] === '|') { cur += '|'; k++; continue; }
    if (s[k] === '|') { cells.push(cur); cur = ''; continue; }
    cur += s[k];
  }
  cells.push(cur);
  return cells.map((c) => c.trim());
}

function tableAlign(sepRow) {
  return splitTableRow(sepRow).map((c) => {
    const l = c.startsWith(':'), r = c.endsWith(':');
    if (l && r) return 'center';
    if (r) return 'right';
    if (l) return 'left';
    return '';
  });
}

// Every app render rebuilds the whole thread's HTML, so the same message text is
// converted again and again. Output depends only on the input string, so memoize
// top-level calls; a long thread then costs lookups, not re-parses.
export const MD_CACHE_CAP = 600;
const _mdCache = new Map();

export function renderMarkdown(src, topLevel = true) {
  if (!topLevel) return renderMarkdownUncached(src, false);
  const key = String(src == null ? '' : src);
  const hit = _mdCache.get(key);
  if (hit !== undefined) return hit;
  const html = renderMarkdownUncached(key, true);
  _mdCache.set(key, html);
  if (_mdCache.size > MD_CACHE_CAP) _mdCache.delete(_mdCache.keys().next().value);
  return html;
}

function renderMarkdownUncached(src, topLevel) {
  let source = String(src == null ? '' : src).replace(/\r\n?/g, '\n');
  // Lift shared images out at the top level only (don't re-scan blockquote
  // recursion, where MEDIA lines would be content, not directives).
  let imagesHtml = '';
  if (topLevel) {
    const ex = extractSharedImages(source);
    source = ex.text;
    imagesHtml = ex.imagesHtml;
  }
  const lines = source.split('\n');
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];

    if (RE.fence.test(line)) {            // fenced code block
      const langMatch = line.match(/^```(\S*)/);
      const lang = langMatch ? langMatch[1].trim() : '';
      i++;
      const buf = [];
      while (i < lines.length && !RE.fence.test(lines[i])) { buf.push(lines[i]); i++; }
      i++; // consume closing fence (if present)
      const preAttr = lang ? ` data-lang="${esc(lang)}"` : '';
      const label = lang ? `<span class="md-code-lang">${esc(lang)}</span>` : '';
      const codeAttr = lang ? ` class="language-${esc(lang)}"` : '';
      out.push(`<pre class="md-code"${preAttr}>${label}<button type="button" class="md-copy-btn" data-act="copyCode" title="Copy" aria-label="Copy code"><svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="5" width="8" height="9" rx="1.5"/><path d="M3 11V3.5A1.5 1.5 0 0 1 4.5 2H10"/></svg></button><code${codeAttr}>${esc(buf.join('\n'))}</code></pre>`);
      continue;
    }
    const mathOneLine = line.match(RE.mathOneLine);
    if (mathOneLine) {                    // single-line $$...$$ or \[...\]
      const raw = (mathOneLine[1] != null ? mathOneLine[1] : mathOneLine[2]).trim();
      out.push(`<div class="math-block" data-math="${esc(raw)}">${esc(raw)}</div>`);
      i++;
      continue;
    }
    if (RE.mathDelim.test(line)) {        // multi-line $$ ... $$ / \[ ... \]
      i++;
      const buf = [];
      let closed = false;
      while (i < lines.length) {
        if (RE.mathDelim.test(lines[i])) { closed = true; break; }
        buf.push(lines[i]); i++;
      }
      if (closed) {
        i++; // consume closing delimiter
        const raw = buf.join('\n');
        out.push(`<div class="math-block" data-math="${esc(raw)}">${esc(raw)}</div>`);
      } else {
        // No closing delimiter before EOF — a still-streaming partial block
        // (the model hasn't finished typing the closing $$/\] yet). Render as
        // plain text instead of a math-block placeholder: feeding incomplete
        // LaTeX to KaTeX would show a visible error card mid-stream that only
        // self-heals once the closing delimiter eventually arrives on a later
        // render.
        out.push(`<p>${inline([line, ...buf].join('\n')).replace(/\n/g, '<br>')}</p>`);
      }
      continue;
    }
    if (RE.blank.test(line)) { i++; continue; }
    const h = line.match(RE.heading);
    if (h) { const n = h[1].length; out.push(`<h${n} class="md-h">${inline(h[2].trim())}</h${n}>`); i++; continue; }
    if (RE.hr.test(line)) { out.push('<hr class="md-hr">'); i++; continue; }
    if (isTableStart(lines, i)) {         // GFM pipe table
      const header = splitTableRow(lines[i]);
      const align = tableAlign(lines[i + 1]);
      i += 2;
      const rows = [];
      while (i < lines.length && !RE.blank.test(lines[i])
             && lines[i].includes('|') && !startsBlock(lines[i])) {
        rows.push(splitTableRow(lines[i])); i++;
      }
      const alignAttr = (idx) => (align[idx] ? ` style="text-align:${align[idx]}"` : '');
      const thead = `<thead><tr>${header
        .map((c, idx) => `<th${alignAttr(idx)}>${inline(c)}</th>`).join('')}</tr></thead>`;
      const tbody = `<tbody>${rows.map((r) => `<tr>${header
        .map((_, idx) => `<td${alignAttr(idx)}>${inline(r[idx] == null ? '' : r[idx])}</td>`)
        .join('')}</tr>`).join('')}</tbody>`;
      out.push(`<table class="md-table">${thead}${tbody}</table>`);
      continue;
    }
    if (RE.quote.test(line)) {            // blockquote (recursive)
      const buf = [];
      while (i < lines.length && RE.quote.test(lines[i])) { buf.push(lines[i].replace(RE.quote, '')); i++; }
      out.push(`<blockquote class="md-quote">${renderMarkdown(buf.join('\n'), false)}</blockquote>`);
      continue;
    }
    if (RE.ul.test(line)) {               // unordered list
      const items = [];
      while (i < lines.length && RE.ul.test(lines[i])) { items.push(lines[i].replace(RE.ul, '')); i++; }
      out.push(`<ul class="md-list">${items.map((t) => `<li>${inline(t)}</li>`).join('')}</ul>`);
      continue;
    }
    if (RE.ol.test(line)) {               // ordered list
      const startMatch = line.match(RE.ol);
      const start = startMatch ? parseInt(startMatch[1], 10) : 1;
      const items = [];
      while (i < lines.length && RE.ol.test(lines[i])) { items.push(lines[i].replace(RE.ol, '')); i++; }
      const startAttr = (Number.isFinite(start) && start !== 1) ? ` start="${start}"` : '';
      out.push(`<ol class="md-list"${startAttr}>${items.map((t) => `<li>${inline(t)}</li>`).join('')}</ol>`);
      continue;
    }
    // paragraph: gather consecutive non-blank lines that don't start a block
    const buf = [];
    while (i < lines.length && !RE.blank.test(lines[i]) && !startsBlock(lines[i])
           && !isTableStart(lines, i)) { buf.push(lines[i]); i++; }
    out.push(`<p>${inline(buf.join('\n')).replace(/\n/g, '<br>')}</p>`);
  }
  return out.join('') + imagesHtml;
}
